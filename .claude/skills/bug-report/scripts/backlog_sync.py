#!/usr/bin/env python3
# VENDORED from lib/backlog_sync.py — do not edit here; edit the source and run `python3 tools/vendor.py`.
"""
Keep the backlog in GitHub issues (`[backlog] storage = "github"` in .backlog-kit.toml).

The issues are the source of truth: one per feature (label `feature`) and one per bug (label `bug`). The
backlog files the other scripts and skills read are a local working copy of them, not committed:

    backlog_sync.py pull <root> [--force]    issues -> features-*.md, bugs-*.md, features/, bugs/
    backlog_sync.py push <root> [--dry-run]  what changed in the working copy -> issues
    backlog_sync.py migrate <root> [--dry-run] [--delay SECONDS]
                                             a backlog kept in files -> issues (safe to run again)

What is not a table row (legends, dependencies, the recommended order) stays in git, in
`<backlog>/templates/`. Needs the `gh` CLI, signed in with access to the repository.
"""
import argparse
import hashlib
import json
import posixpath
import re
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import backlog_kit as bk
import gitread

# file -> (table heading, kind, table name)
TABLES = {
    "features-planned.md": ("## Feature List", "feature", "planned"),
    "features-implemented.md": ("## Feature List", "feature", "implemented"),
    "bugs-open.md": ("## Bug List", "bug", "open"),
    "bugs-fixed.md": ("## Bug List", "bug", "fixed"),
}
DIRS = {"feature": "features", "bug": "bugs"}
STATE_FILE = ".backlog-sync.json"
TEMPLATES = "templates"
TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}
BODY_LIMIT = 65536
GUARD = "<!--bk-->"
MARKER_RE = re.compile(r"\A<!-- backlog-kit:item (feature|bug) (\S+) -->\n")
FIELDS_END = "<!-- backlog-kit:fields-end -->"
CODE_RE = re.compile(r"(^(?:```|~~~).*?^(?:```|~~~)[^\n]*$|``[^\n]*?``|`[^`\n]*`)", re.M | re.S)


class SyncError(Exception):
    pass


# Where a relative link of the backlog points to on GitHub; set by use_links before anything is written.
LINKS = {"repo": "", "branch": "HEAD", "backlog": "docs/backlog"}
LINK_RE = re.compile(r"\[([^\]\n]*)\]\((?![A-Za-z][\w+.-]*:|#|/)([^)\s]+)\)")


def use_links(repo, cfg):
    LINKS.update(repo=repo, branch=cfg["git"]["integration_branch"],
                 backlog=bk.norm_path(cfg["paths"]["backlog_dir"]).strip("/"))


# --- GitHub ------------------------------------------------------------------

def gh(args, payload=None, tries=8):
    """`gh api <args>`, parsed. A rate limit is waited out; any other failure raises."""
    cmd = ["gh", "api", *args] + (["--input", "-"] if payload is not None else [])
    wait = 60
    for attempt in range(tries):
        p = subprocess.run(cmd, input=json.dumps(payload) if payload is not None else None,
                           capture_output=True, text=True, encoding="utf-8")
        if p.returncode == 0:
            return json.loads(p.stdout) if p.stdout.strip() else None
        msg = (p.stderr + p.stdout).lower()
        if ("rate limit" in msg or "submitted too quickly" in msg) and attempt < tries - 1:
            print(f"rate limited, waiting {wait}s", file=sys.stderr, flush=True)
            time.sleep(wait)
            wait = min(wait * 2, 900)
            continue
        raise SyncError(f"gh api {' '.join(args)} failed: {p.stderr.strip() or p.stdout.strip()}")


def repo_name(root, cfg):
    name = cfg["backlog"]["repo"]
    if not name:
        url = gitread.origin_url(root)
        m = re.search(r"([^/:]+/[^/]+?)(?:\.git)?/?$", url)
        if not m:
            raise SyncError('no repository: set [backlog] repo = "owner/name" in .backlog-kit.toml')
        name = m.group(1)
    return name


def list_issues(repo):
    """{(kind, id): issue} for the backlog's issues, plus notes about the ones that were left out."""
    found, notes, seen = {}, [], set()
    for label in ("feature", "bug"):
        page = 1
        while True:
            batch = gh([f"repos/{repo}/issues?state=all&labels={label}&per_page=100&page={page}"])
            for issue in batch:
                if "pull_request" in issue or issue["number"] in seen:
                    continue
                seen.add(issue["number"])
                body = (issue.get("body") or "").replace("\r\n", "\n")
                m = MARKER_RE.match(body)
                if not m:
                    if issue["state"] == "open":
                        notes.append(f"#{issue['number']} has the label `{label}` but is not a backlog item "
                                     "(bring it in with backlog-import)")
                    continue
                # Anyone can open an issue on a public repository; its text would become a build spec.
                if issue.get("author_association") not in TRUSTED:
                    notes.append(f"#{issue['number']} ignored: its author is not an owner, member or collaborator")
                    continue
                key = (m.group(1), m.group(2))
                if key in found:
                    notes.append(f"#{issue['number']} repeats {key[0]} {key[1]} of #{found[key]['number']}: ignored")
                    if issue["number"] > found[key]["number"]:
                        continue
                found[key] = issue
            if len(batch) < 100:
                break
            page += 1
    return found, notes


# --- text --------------------------------------------------------------------

def guard(text):
    """Stop `@name` from notifying a stranger and `#12` from linking an unrelated issue or PR."""
    parts = CODE_RE.split(text)
    for i in range(0, len(parts), 2):                                   # odd parts are code
        parts[i] = re.sub(r"(?<![\w/.])@(?=[A-Za-z0-9])", "@" + GUARD, parts[i])
        parts[i] = re.sub(r"(?<![\w&/])(?<!PR )#(?=\d)", "#" + GUARD, parts[i])
    return "".join(parts)


def unguard(text):
    return text.replace(GUARD, "")


def link_out(text, own):
    """Rewrite the relative links, which lead nowhere from an issue page. A link to the item's own details file
    becomes plain text (the text is below); one to another item searches its issue; any other goes to the file
    in the repository. Each keeps the original, so that link_in restores it."""
    def swap(m):
        label, target = m.group(1), m.group(2)
        if target == own and re.fullmatch(r"[\w.-]+", label):
            return f"{label}<!--bk-link:{target}-->"
        path = target.split("#")[0]
        other = re.match(r"^(?:features/0*(\d+)-|bugs/(BUG-\d+))", path)
        if other:
            name = f"Feature+{other.group(1)}" if other.group(1) else other.group(2)
            url = f"https://github.com/{LINKS['repo']}/issues?q=in%3Atitle+%22{name}%3A%22"
        else:
            full = posixpath.normpath(posixpath.join(LINKS["backlog"], path))
            url = f"https://github.com/{LINKS['repo']}/blob/{LINKS['branch']}/{full}"
        return f"[{label}]({url}#bk:{target})"

    parts = CODE_RE.split(text)
    for i in range(0, len(parts), 2):
        parts[i] = LINK_RE.sub(swap, parts[i])
    return "".join(parts)


def link_in(text):
    text = re.sub(r"([\w.-]+)<!--bk-link:([^>\s]+)-->", r"[\1](\2)", text)
    return re.sub(r"\]\(https://github\.com/[^)\s]*?#bk:([^)\s]+)\)", r"](\1)", text)


def raw_cells(line):
    parts = re.split(r"(?<!\\)\|", line.strip())
    if parts and not parts[0].strip():
        parts = parts[1:]
    if parts and not parts[-1].strip():
        parts = parts[:-1]
    return [p.strip() for p in parts]


def split_table(text, heading):
    """(lines before the rows, header, [row cells], lines after), or None without that table."""
    lines = text.split("\n")
    start = next((i for i, ln in enumerate(lines) if ln.strip() == heading), None)
    if start is None:
        return None
    i = start + 1
    while i < len(lines) and not lines[i].lstrip().startswith("|"):
        if lines[i].startswith("## "):
            return None
        i += 1
    if i + 1 >= len(lines):
        return None
    header, first = raw_cells(lines[i]), i + 2
    end, rows = first, []
    while end < len(lines):
        if lines[end].lstrip().startswith("|"):
            rows.append(raw_cells(lines[end]))
        elif not (lines[end].strip() == "" and end + 1 < len(lines) and lines[end + 1].lstrip().startswith("|")):
            break
        end += 1
    return lines[:first], header, rows, lines[end:]


# --- items -------------------------------------------------------------------

def item_id(kind, row):
    cell = row.get("#" if kind == "feature" else "Bug ID", "")
    m = re.match(r"^\[([^\]]+)\]\([^)]*\)$", cell)
    return bk.strip_backticks(m.group(1) if m else cell)


def detail_path(backlog, kind, ident):
    folder = backlog / DIRS[kind]
    if not folder.is_dir():
        return None
    for p in sorted(folder.glob("*.md")):
        if kind == "bug" and p.stem == ident:
            return p
        if kind == "feature" and (m := re.match(r"^(\d+)-", p.name)) and ident.isdigit() and int(m.group(1)) == int(ident):
            return p
    return None


def base_id(ident):
    """`BUG-070~2`, the second bug that was given the id BUG-070, reads BUG-070 in the files."""
    return ident.split("~")[0]


def sections(text, ident):
    """The parts of a details file that holds one `# BUG-NNN` section for each bug that shares the id."""
    return [s.strip("\n") for s in re.split(rf"(?m)^(?=# {re.escape(ident)}\b)", text) if s.strip()]


def read_items(backlog):
    """{(kind, id): {table, row, file, text}} from the working copy."""
    items, shared = {}, {}
    for name, (heading, kind, table) in TABLES.items():
        path = backlog / name
        if not path.is_file():
            continue
        parts = split_table(path.read_text(encoding="utf-8"), heading)
        if not parts:
            raise SyncError(f"{path}: no table under {heading}")
        header = parts[1]
        for cells in parts[2]:
            row = {h: (cells[i] if i < len(cells) else "") for i, h in enumerate(header)}
            ident = item_id(kind, row)
            if not ident:
                raise SyncError(f"{path}: a row has no id: {cells}")
            detail = detail_path(backlog, kind, ident)
            if (kind, ident) in items:
                shared.setdefault((kind, ident), [(kind, ident)])
                key = (kind, f"{ident}~{len(shared[(kind, ident)]) + 1}")
                shared[(kind, ident)].append(key)
            else:
                key = (kind, ident)
            items[key] = {
                "table": table, "row": row,
                "file": detail.name if detail else "",
                "text": detail.read_text(encoding="utf-8").strip("\n") if detail else "",
            }
    for (kind, ident), keys in shared.items():
        parts = sections(items[keys[0]]["text"], ident)
        if len(parts) != len(keys):
            raise SyncError(f"{kind} {ident} is in the backlog {len(keys)} times and its file does not hold "
                            "one section for each: give them different ids")
        for key, text in zip(keys, parts):
            items[key]["text"] = text
    return items


def title_of(kind, ident, item):
    if kind == "feature":
        return f"Feature {ident}: {bk.strip_backticks(item['row'].get('Change name', ''))}"[:250]
    first = item["text"].split("\n", 1)[0]
    m = re.match(r"^#\s+(?:\[?BUG-\d+\]?\s*[—–:-]\s*)?(.+)$", first)
    text = m.group(1) if m else item["row"].get("Summary", "")
    return f"{base_id(ident)}: {text.strip()}"[:250]


def state_of(item):
    if item["table"] in ("implemented", "fixed"):
        return "closed", "completed"
    status = item["row"].get("Status", "")
    if "Won't fix" in status or "Cannot reproduce" in status:
        return "closed", "not_planned"
    return "open", None


def render(kind, ident, item):
    """(title, body, state, state_reason) of the issue of an item."""
    own = f"{DIRS[kind]}/{item['file']}" if item["file"] else ""
    fields = [("Table", item["table"]), ("File", item["file"])] + list(item["row"].items())
    body = (f"<!-- backlog-kit:item {kind} {ident} -->\n| Field | Value |\n| --- | --- |\n"
            + "".join(f"| {k} | {guard(link_out(v, own))} |\n" for k, v in fields)
            + f"{FIELDS_END}\n\n" + guard(link_out(item["text"], own)) + "\n")
    if len(body) > BODY_LIMIT:
        raise SyncError(f"{kind} {ident}: its text is longer than a GitHub issue allows ({len(body)} > {BODY_LIMIT})")
    return (guard(title_of(kind, ident, item)), body) + state_of(item)


def parse_body(body):
    """The item an issue body describes, as read_items returns it."""
    body = body.replace("\r\n", "\n")
    head, sep, text = link_in(body).partition(FIELDS_END)
    if not sep:
        raise SyncError("the end of the fields table is missing")
    fields = {}
    for line in head.split("\n")[3:]:
        cells = raw_cells(line)
        if cells:
            fields[cells[0]] = unguard(cells[1]) if len(cells) > 1 else ""
    return {"table": fields.pop("Table"), "file": fields.pop("File", ""), "row": fields,
            "text": unguard(text).strip("\n")}


def digest(item):
    return hashlib.sha256(json.dumps([item["table"], item["file"], item["row"], item["text"]],
                                     sort_keys=True).encode()).hexdigest()


def sort_key(table, kind, ident, item):
    row = item["row"]
    if table in ("implemented", "fixed"):
        cell = row.get("Details" if table == "implemented" else "Fixed", "")
        dates = re.findall(r"\d{4}-\d{2}-\d{2}", cell)
        return (dates[-1] if dates else "", bk.id_number(base_id(ident)), ident)
    return ("", bk.id_number(base_id(ident)), ident)


# --- the working copy --------------------------------------------------------

def load_state(backlog):
    path = backlog / STATE_FILE
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"items": {}, "files": {}}


def save_state(backlog, state):
    (backlog / STATE_FILE).write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def text_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""


def unpushed(backlog, state):
    if not state["items"]:
        return []
    items = read_items(backlog)
    return [f"{k} {i}" for (k, i), item in items.items()
            if state["items"].get(f"{k} {i}", {}).get("digest") != digest(item)]


def write_templates(backlog):
    (backlog / TEMPLATES).mkdir(exist_ok=True)
    for name, (heading, _, _) in TABLES.items():
        path = backlog / name
        if not path.is_file():
            continue
        before, _, _, after = split_table(path.read_text(encoding="utf-8"), heading)
        (backlog / TEMPLATES / name).write_text("\n".join(before + after), encoding="utf-8")


def pull(root, cfg, force=False):
    backlog = bk.Paths(root, cfg).backlog
    state = load_state(backlog)
    if not force:
        pending = unpushed(backlog, state)
        if pending:
            raise SyncError("the working copy has changes that are not in GitHub yet (" + ", ".join(pending[:5])
                            + "): run `push` first, or `pull --force` to drop them")
    missing = [n for n in TABLES if not (backlog / TEMPLATES / n).is_file()]
    if missing:
        raise SyncError(f"no {TEMPLATES}/{missing[0]} in {backlog}: run `migrate` once")
    issues, notes = list_issues(repo_name(root, cfg))
    items = {}
    for key, issue in issues.items():
        try:
            items[key] = parse_body(issue["body"])
        except (SyncError, KeyError, IndexError) as e:
            raise SyncError(f"#{issue['number']} cannot be read: {e}")
        if issue["state"] == "closed" and state_of(items[key])[0] == "open":
            notes.append(f"#{issue['number']} is closed on GitHub but still {items[key]['table']} in the backlog: "
                         "archive it, or reopen the issue")
    for kind, folder in DIRS.items():
        (backlog / folder).mkdir(parents=True, exist_ok=True)
        keep = {item["file"] for (k, _), item in items.items() if k == kind}
        for p in (backlog / folder).glob("*.md"):
            if p.name not in keep:
                p.unlink()
    texts = {}
    for kind, ident in sorted(items, key=lambda k: (k[0], bk.id_number(base_id(k[1])), k[1])):
        item = items[(kind, ident)]
        if item["file"]:
            if Path(item["file"]).name != item["file"]:
                raise SyncError(f"unsafe file name in an issue: {item['file']}")
            texts.setdefault((kind, item["file"]), []).append(item["text"])
    for (kind, name), parts in texts.items():
        (backlog / DIRS[kind] / name).write_text("\n\n".join(parts) + "\n", encoding="utf-8")
    for name, (heading, kind, table) in TABLES.items():
        template = (backlog / TEMPLATES / name).read_text(encoding="utf-8")
        before, header, _, after = split_table(template, heading)
        mine = sorted(((i, item) for (k, i), item in items.items() if k == kind and item["table"] == table),
                      key=lambda p: sort_key(table, kind, *p))
        rows = ["| " + " | ".join(item["row"].get(h, "") for h in header) + " |" for _, item in mine]
        (backlog / name).write_text("\n".join(before + rows + after), encoding="utf-8")
    local = read_items(backlog)
    save_state(backlog, {"items": {f"{k} {i}": {"number": issues[(k, i)]["number"],
                                               "updated_at": issues[(k, i)]["updated_at"],
                                               "digest": digest(local[(k, i)])} for k, i in local},
                         "files": {n: text_digest(backlog / TEMPLATES / n) for n in TABLES}})
    return {"pulled": len(local), "notes": notes}


def ensure_labels(repo):
    have, page = set(), 1
    while True:
        batch = gh([f"repos/{repo}/labels?per_page=100&page={page}"])
        have |= {label["name"].lower() for label in batch}
        if len(batch) < 100:
            break
        page += 1
    for name, color in (("feature", "1d76db"), ("bug", "d73a4a")):
        if name not in have:
            gh(["-X", "POST", f"repos/{repo}/labels"], {"name": name, "color": color})


def write_issue(repo, number, kind, ident, item, delay):
    """Create (number None) or update the issue of an item; returns it."""
    title, body, state, reason = render(kind, ident, item)
    if number is None:
        issue = gh(["-X", "POST", f"repos/{repo}/issues"], {"title": title, "body": body, "labels": [kind]})
        time.sleep(delay)
        if state == "open":
            return issue
        payload = {"state": state, "state_reason": reason}
        number = issue["number"]
    else:
        payload = {"title": title, "body": body, "state": state}
        if reason:
            payload["state_reason"] = reason
    issue = gh(["-X", "PATCH", f"repos/{repo}/issues/{number}"], payload)
    time.sleep(delay)
    return issue


def push(root, cfg, dry_run=False, delay=1.0):
    backlog = bk.Paths(root, cfg).backlog
    state = load_state(backlog)
    if not state["items"] and not state["files"]:
        raise SyncError("nothing was pulled in this checkout: run `pull` first")
    items = read_items(backlog)
    out = {"created": [], "updated": [], "conflicts": [], "notes": []}
    changed = {k: v for k, v in items.items() if state["items"].get(f"{k[0]} {k[1]}", {}).get("digest") != digest(v)}
    gone = [k for k in state["items"] if tuple(k.split(" ", 1)) not in items]
    if gone:
        out["notes"].append("rows removed locally, their issues were left as they are: " + ", ".join(gone))
    if changed:
        repo = repo_name(root, cfg)
        use_links(repo, cfg)
        for key, item in changed.items():
            render(*key, item)                                          # fail before the first write
        remote, _ = list_issues(repo)
        if not dry_run:
            ensure_labels(repo)
        for (kind, ident), item in changed.items():
            name, known, there = f"{kind} {ident}", state["items"].get(f"{kind} {ident}"), remote.get((kind, ident))
            if there and (not known or there["updated_at"] != known["updated_at"]):
                if digest(parse_body(there["body"])) != digest(item):
                    out["conflicts"].append(f"{name}: #{there['number']} changed on GitHub since the last pull"
                                            if known else f"{name}: #{there['number']} already uses this id")
                    continue
            out["updated" if there else "created"].append(name)
            if dry_run:
                continue
            issue = write_issue(repo, there["number"] if there else None, kind, ident, item, delay)
            state["items"][name] = {"number": issue["number"], "updated_at": issue["updated_at"], "digest": digest(item)}
            save_state(backlog, state)
    if not dry_run:
        write_templates(backlog)
    return out


def add_dates(root, backlog):
    """The history scripts date a delivered feature from git when its row says nothing. The working copy is not
    committed, so write that date into the row before the move."""
    import backlog_history as bh
    path = backlog / "features-implemented.md"
    if not path.is_file():
        return 0
    before, header, rows, after = split_table(path.read_text(encoding="utf-8"), "## Feature List")
    if "Details" not in header:
        return 0
    col, rel = header.index("Details"), path.relative_to(root).as_posix()
    dates, added = bh.feature_dates(root, rel), 0
    for cells in rows:
        cells += [""] * (len(header) - len(cells))
        num = bk.strip_backticks(cells[0])
        if num.isdigit() and not bh.archived_date(cells[col]) and not bh.sdd_date(cells[col]):
            day = dates.get(int(num), date.today())
            cells[col] = f"{cells[col]} · archived {day.isoformat()}".lstrip(" ·")
            added += 1
    path.write_text("\n".join(before + ["| " + " | ".join(c) + " |" for c in rows] + after), encoding="utf-8")
    return added


def migrate(root, cfg, dry_run=False, delay=8.0):
    """Create an issue for every item of the file backlog. Items that already have one are updated only when
    they differ, so an interrupted run is finished by running it again."""
    paths = bk.Paths(root, cfg)
    backlog = paths.backlog
    if not (backlog / "features-planned.md").is_file() and not (backlog / "bugs-open.md").is_file():
        raise SyncError(f"no backlog in {backlog}")
    repo = repo_name(root, cfg)
    use_links(repo, cfg)
    dated = 0 if dry_run else add_dates(Path(root), backlog)
    items = read_items(backlog)
    for key, item in items.items():
        render(*key, item)
    used = {(k, item["file"]) for (k, _), item in items.items()}
    orphans = [f"{d}/{p.name}" for k, d in DIRS.items() for p in sorted((backlog / d).glob("*.md"))
               if (k, p.name) not in used]
    counts = {}
    for (kind, _), item in items.items():
        counts[f"{kind} {item['table']}"] = counts.get(f"{kind} {item['table']}", 0) + 1
    out = {"items": counts, "dates_added": dated, "files_without_a_row": orphans, "created": 0, "updated": 0, "unchanged": 0}
    if dry_run:
        return out
    ensure_labels(repo)
    remote, notes = list_issues(repo)
    out["notes"] = notes
    order = sorted(items, key=lambda k: (k[0] != "feature", bk.id_number(base_id(k[1])), k[1]))
    for n, key in enumerate(order, 1):
        item, there = items[key], remote.get(key)
        wanted = render(*key, item)                     # the body itself: an older rendering is rewritten
        if there and there["body"].replace("\r\n", "\n") == wanted[1] and there["state"] == wanted[2]:
            out["unchanged"] += 1
            continue
        issue = write_issue(repo, there["number"] if there else None, *key, item, delay)
        if issue.get("author_association") not in TRUSTED:
            raise SyncError(f"#{issue['number']} was created as {issue.get('author_association')}: pull would ignore it")
        out["updated" if there else "created"] += 1
        print(f"{n}/{len(order)} {key[0]} {key[1]} -> #{issue['number']}", file=sys.stderr, flush=True)
    write_templates(backlog)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["pull", "push", "migrate"])
    ap.add_argument("root")
    ap.add_argument("--force", action="store_true", help="pull: drop changes that were not pushed")
    ap.add_argument("--dry-run", action="store_true", help="push, migrate: say what would be written")
    ap.add_argument("--delay", type=float, help="seconds between writes (GitHub limits how fast issues are made)")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    cfg = bk.load_config(root)
    try:
        if cfg["backlog"]["storage"] != "github":
            if args.command != "migrate":
                bk.emit({"storage": cfg["backlog"]["storage"], "notes": ["the backlog is kept in files: nothing to sync"]})
                return 0
            raise SyncError('set [backlog] storage = "github" in .backlog-kit.toml first')
        if args.command == "pull":
            result = pull(root, cfg, args.force)
        elif args.command == "push":
            result = push(root, cfg, args.dry_run, 1.0 if args.delay is None else args.delay)
        else:
            result = migrate(root, cfg, args.dry_run, 8.0 if args.delay is None else args.delay)
    except SyncError as e:
        print(f"backlog-sync: {e}", file=sys.stderr)
        return 1
    bk.emit(result)
    return 1 if result.get("conflicts") else 0


if __name__ == "__main__":
    sys.exit(main())
