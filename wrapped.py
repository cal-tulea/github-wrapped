#!/usr/bin/env python3
"""GitHub wrapped: turn your year on GitHub into a tap-through story.

Needs Python 3.9+ and the GitHub CLI (https://cli.github.com), signed in with
`gh auth login`. It only reads from GitHub. The page is saved on your computer.

    python3 wrapped.py                  this year, every repo you can see
    python3 wrapped.py --public-only    leave private repos out, for sharing
    python3 wrapped.py --year 2025
    python3 wrapped.py --user NAME      someone else, from their public work
"""
import argparse
import base64
import collections
import datetime as dt
import json
import pathlib
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

COMMIT = "oid messageHeadline author{date user{id}} additions parents{totalCount}"
WORKERS = 20  # requests at the same time; GitHub allows up to 100
SLOTS = threading.Semaphore(WORKERS)
MAX_BRANCHES = 300
SIGN_IN = "You are not signed in to GitHub. Run this, then try again: gh auth login"


def gql(query, partial=False, tries=3, **variables):
    """Ask GitHub. With partial=True, parts it refuses come back empty instead of failing everything."""
    args = ["gh", "api", "graphql", "-f", "query=" + query]
    for k, v in variables.items():
        if v is not None:
            args += ["-f", f"{k}={v}"]
    for turn in range(tries):
        with SLOTS:
            r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=120)
        try:
            data = json.loads(r.stdout).get("data")
        except ValueError:
            data = None
        if data and (partial or not r.returncode):
            return data
        # Busy or rate limited: wait a little, then try again. Anything else will not improve.
        if not any(x in r.stderr for x in ("HTTP 5", "rate limit", "HTTP 429", "timeout", "Something went wrong")):
            break
        if turn < tries - 1:
            time.sleep(40 if "secondary rate" in r.stderr else 1 + turn * 6)
    raise RuntimeError(r.stderr.strip() or "GitHub request failed")


def chunks(items, size):
    return [items[i:i + size] for i in range(0, len(items), size)]


def attempt(job, *args):
    try:
        return job(*args)
    except (RuntimeError, subprocess.TimeoutExpired):
        return None


class Reader:
    """Reads one person's commits from many repos with as few requests as possible."""

    def __init__(self, me, since, until):
        self.me = me
        self.since = since
        self.mine = f'author:{{id:"{me}"}},since:"{since}",until:"{until}"'

    def repo(self, r):
        owner, name = r["full"].split("/")
        return f'repository(owner:"{owner}",name:"{name}")'

    def first_look(self, batch):
        """The newest 100 commits on the main branch, and the first 100 branch names, for a few repos at once."""
        parts = []
        for i, r in enumerate(batch):
            refs = 'refs(refPrefix:"refs/heads/",first:100){pageInfo{hasNextPage endCursor} nodes{name target{...on Commit{oid committedDate}}}}' if r["member"] else ""
            parts.append(f"r{i}:{self.repo(r)}{{defaultBranchRef{{target{{...on Commit{{history(first:100,{self.mine}){{"
                         f"totalCount pageInfo{{hasNextPage endCursor}} nodes{{{COMMIT}}}}}}}}}}}{refs}}}")
        # A group gets one try. If a huge repo makes it time out, its repos are asked for separately.
        data = attempt(gql, "{" + " ".join(parts) + "}", True, 1 if len(batch) > 1 else 3)
        return data and [data.get(f"r{i}") for i in range(len(batch))]

    def history(self, r, ref, cursor):
        """One page of your commits on a branch."""
        got = gql("query($ref:String!,$cur:String){" + self.repo(r) + "{ref(qualifiedName:$ref){target{...on Commit{history(first:100,after:$cur,"
                  + self.mine + "){pageInfo{hasNextPage endCursor} nodes{" + COMMIT + "}}}}}}}", ref="refs/heads/" + ref, cur=cursor)
        return got["repository"]["ref"]["target"]["history"]

    def walk(self, r, ref, cursor=None):
        """All of your commits on a branch, page after page."""
        out = []
        while True:
            h = self.history(r, ref, cursor)
            out += h["nodes"]
            if not h["pageInfo"]["hasNextPage"]:
                return out
            cursor = h["pageInfo"]["endCursor"]

    def more_branches(self, r, cursor):
        out = []
        while cursor:
            refs = gql("query($cur:String){" + self.repo(r) + '{refs(refPrefix:"refs/heads/",first:100,after:$cur){pageInfo{hasNextPage endCursor} '
                       "nodes{name target{...on Commit{oid committedDate}}}}}}", cur=cursor)["repository"]["refs"]
            out += refs["nodes"]
            cursor = refs["pageInfo"]["hasNextPage"] and refs["pageInfo"]["endCursor"]
        return out

    def only_on(self, r, names):
        """Commits on these branches that the main branch does not have. A branch maps to None if GitHub could not compare it."""
        parts = [f"b{i}:compare(headRef:{json.dumps(n)}){{aheadBy commits(first:100){{nodes{{{COMMIT}}}}}}}" for i, n in enumerate(names)]
        data = attempt(gql, "{" + self.repo(r) + "{defaultBranchRef{" + " ".join(parts) + "}}}", True, 1 if len(names) > 1 else 3)
        if data is None and len(names) > 1:
            return {k: v for n in names for k, v in self.only_on(r, [n]).items()}
        got = ((data or {}).get("repository") or {}).get("defaultBranchRef") or {}
        out = {}
        for i, n in enumerate(names):
            c = got.get(f"b{i}")
            out[n] = c["commits"]["nodes"] if c and c["aheadBy"] <= 100 else None
        return out

    def finish(self, r, look, pool):
        """Everything after the first look at one repo. Returns its commits, and whether all of it could be read."""
        if not look["defaultBranchRef"]:
            return {}, True  # an empty repo
        whole = True
        h = look["defaultBranchRef"]["target"]["history"]
        mine = {c["oid"]: c for c in h["nodes"]}
        refs = look.get("refs")
        later = refs and refs["pageInfo"]["hasNextPage"] and pool.submit(attempt, self.more_branches, r, refs["pageInfo"]["endCursor"])
        if h["pageInfo"]["hasNextPage"]:
            # Cursors look like "<commit> <position>", so later pages can be fetched side by side.
            head, _, spot = h["pageInfo"]["endCursor"].partition(" ")
            starts = [f"{head} {n}" for n in range(99, h["totalCount"] - 1, 100)] if spot == "99" else []
            for page in list(pool.map(lambda c: attempt(self.history, r, r["branch"], c), starts)):
                mine.update((c["oid"], c) for c in (page or {"nodes": []})["nodes"])
            if len(mine) != h["totalCount"]:  # something was missed: read it again in order
                rest = attempt(self.walk, r, r["branch"], h["pageInfo"]["endCursor"])
                mine.update((c["oid"], c) for c in rest or [])
                whole = rest is not None
        if not refs:
            return mine, whole
        extra = later.result() if later else []
        live = [b for b in refs["nodes"] + (extra or []) if b["name"] != r["branch"] and b["target"].get("committedDate", "") >= self.since
                and b["target"]["oid"] not in mine]
        live.sort(key=lambda b: b["target"]["committedDate"], reverse=True)
        whole = whole and extra is not None and len(live) <= MAX_BRANCHES
        # Branches that point at the same commit only need one look.
        names = list({b["target"]["oid"]: b["name"] for b in live[:MAX_BRANCHES]}.values())
        unclear = []
        for part in list(pool.map(lambda n: self.only_on(r, n), chunks(names, 10))):
            for name, commits in part.items():
                if commits is None:
                    unclear.append(name)
                for c in commits or []:
                    if ((c["author"] or {}).get("user") or {}).get("id") == self.me:
                        mine[c["oid"]] = c
        for commits in list(pool.map(lambda n: attempt(self.walk, r, n), unclear)):
            whole = whole and commits is not None
            mine.update((c["oid"], c) for c in commits or [])
        return mine, whole

    def read(self, repos):
        """Returns {repo: commits}, the repos that could not be read, and the repos read only in part."""
        found, skipped, partial = {}, [], []
        # Each repo moves on as soon as it can, so a slow one never holds up the others. `steps` runs the
        # repos and `pool` their requests; they are separate so that a repo can never block its own requests.
        with ThreadPoolExecutor(64) as pool, ThreadPoolExecutor(64) as steps:
            jobs = {steps.submit(self.first_look, part): part for part in chunks(repos, 6)}
            while jobs:
                for job in wait(jobs, return_when=FIRST_COMPLETED).done:
                    part = jobs.pop(job)
                    if isinstance(part, dict):
                        found[part["full"]], whole = job.result()
                        if not whole:
                            partial.append(part["full"])
                    elif job.result() is None and len(part) > 1:
                        jobs.update((steps.submit(self.first_look, [r]), [r]) for r in part)
                    else:
                        for r, look in zip(part, job.result() or [None]):
                            if look is None:
                                skipped.append(r["full"])
                            else:
                                jobs[steps.submit(self.finish, r, look, pool)] = r
        return found, skipped, sorted(partial)


def find_person(user):
    """The signed-in person, or the public profile of `user`. Also says if it is you."""
    viewer = gql("{viewer{id login name}}")["viewer"]
    if not user or user.lower() == viewer["login"].lower():
        return viewer, True
    try:
        return gql("query($u:String!){user(login:$u){id login name}}", u=user)["user"], False
    except RuntimeError as e:
        if "Could not resolve to a User" in str(e):
            sys.exit(f"There is no GitHub user called {user}. Check the spelling; organizations do not work here.")
        raise


def collect(year, public_only, me, is_you):
    first, last = dt.date(year, 1, 1), dt.date(year, 12, 31)
    # A day of padding each side, because commits are dated in their author's time zone below.
    since = f"{first - dt.timedelta(1)}T00:00:00Z"
    until = f"{last + dt.timedelta(1)}T23:59:59Z"

    repos = {}
    fields = "nameWithOwner description isPrivate isFork primaryLanguage{name} defaultBranchRef{name}"

    def add(n, member):
        if n["nameWithOwner"] in repos:
            return
        repos[n["nameWithOwner"]] = dict(
            member=member,
            full=n["nameWithOwner"], desc=n["description"] or "", private=n["isPrivate"], fork=n["isFork"],
            lang=(n["primaryLanguage"] or {}).get("name"), branch=(n["defaultBranchRef"] or {}).get("name"))

    # Work in other people's repos. GitHub lists at most 100 per request, so ask month by month.
    def month(m):
        end = dt.date(year + m // 12, m % 12 + 1, 1) - dt.timedelta(1)
        got = gql("""query($u:String!,$a:DateTime!,$b:DateTime!){user(login:$u){contributionsCollection(from:$a,to:$b){
          commitContributionsByRepository(maxRepositories:100){repository{%s}}}}}""" % fields,
                  u=me["login"], a=f"{year}-{m:02}-01T00:00:00Z", b=f"{end}T23:59:59Z")
        return [x["repository"] for x in got["user"]["contributionsCollection"]["commitContributionsByRepository"]]

    # Both lists are slow to load, so ask for them at the same time.
    with ThreadPoolExecutor(WORKERS) as pool:
        months = [pool.submit(month, m) for m in range(1, 13)]
        # GitHub only answers for collaborator and organization repos when they are your own.
        # Its `affiliations` filter describes the signed-in person, so it hides everything when asking about someone else.
        mine = "OWNER,COLLABORATOR,ORGANIZATION_MEMBER"
        kinds = f"affiliations:[{mine}],ownerAffiliations:[{mine}]" if is_you else "ownerAffiliations:[OWNER]"
        cur = None
        while True:
            page = gql("""query($u:String!,$cur:String){user(login:$u){repositories(first:100,after:$cur,
              %s,
              orderBy:{field:PUSHED_AT,direction:DESC}){pageInfo{hasNextPage endCursor} nodes{pushedAt %s}}}}""" % (kinds, fields), u=me["login"], cur=cur)["user"]["repositories"]
            fresh = [n for n in page["nodes"] if n and n["pushedAt"] and n["pushedAt"] >= since]
            for n in fresh:
                add(n, True)
            if not page["pageInfo"]["hasNextPage"] or len(fresh) < len(page["nodes"]):
                break
            cur = page["pageInfo"]["endCursor"]
        for job in months:
            for n in job.result():
                add(n, False)

    todo = [r for r in repos.values() if not (public_only and r["private"])]
    todo.sort(key=lambda r: r["fork"])  # originals first, so a fork never claims their commits
    print(f"Reading {len(todo)} repos for {me['login']}...", file=sys.stderr)

    found, skipped, partial = Reader(me["id"], since, until).read(todo)
    taken, commits = set(), []
    for r in todo:
        for c in found.get(r["full"], {}).values():
            when = dt.datetime.fromisoformat(c["author"]["date"].replace("Z", "+00:00"))  # in the author's own time zone
            if c["oid"] in taken or when.year != year or c["parents"]["totalCount"] > 1:
                continue
            taken.add(c["oid"])
            commits.append(dict(repo=r["full"], when=when, add=c["additions"], msg=c["messageHeadline"]))

    for full in skipped:
        print(f"  Skipped {full}: GitHub would not let me read it.", file=sys.stderr)
    for full in partial:
        print(f"  {full} is large, so some of its branches were not read.", file=sys.stderr)
    return me, repos, commits


def streak(days):
    best = run = 0
    prev = None
    for d in sorted(days):
        run = run + 1 if prev and (d - prev).days == 1 else 1
        best, prev = max(best, run), d
    return best


def shipping_style(commits, days, longest):
    n = len(commits)
    share = lambda test: sum(1 for c in commits if test(c["when"])) / n
    if share(lambda w: (w.date() + dt.timedelta(1)).day == 1) >= 0.4:
        return "The last-day shipper", "A big share of your commits landed on the final day of a month."
    if longest >= 14:
        return "The streak keeper", f"You committed {longest} days in a row."
    if share(lambda w: w.hour >= 22 or w.hour < 5) >= 0.35:
        return "The night shipper", "A big share of your commits landed between 10 pm and 5 am."
    if share(lambda w: w.weekday() >= 5) >= 0.45:
        return "The weekend builder", "Saturdays and Sundays did a lot of the work."
    if n / len(days) >= 8:
        return "The sprinter", "Few days, lots of commits on each."
    if share(lambda w: w.hour < 9) >= 0.35:
        return "The early shipper", "A big share of your commits landed before 9 am."
    return "The steady shipper", "Your commits were spread out, with no last-minute rush."


def summarise(year, me, repos, commits):
    days = collections.Counter(c["when"].date() for c in commits)
    big_day, big_n = max(days.items(), key=lambda x: (x[1], x[0]))
    longest = streak(days)
    per = {}
    for c in commits:
        p = per.setdefault(c["repo"], dict(commits=0, lines=0, days=set()))
        p["commits"] += 1
        p["lines"] += c["add"]
        p["days"].add(c["when"].date())
    ranked = sorted(per.items(), key=lambda x: (-x[1]["commits"], -x[1]["lines"]))
    short = collections.Counter(full.split("/")[1] for full in per)
    label = lambda full: full if short[full.split("/")[1]] > 1 else full.split("/")[1]
    langs = collections.Counter()
    for full, p in per.items():
        if repos[full]["lang"]:
            langs[repos[full]["lang"]] += p["lines"]
    top, t = ranked[0]
    first = min(commits, key=lambda c: c["when"])
    heavy = max(commits, key=lambda c: c["add"])
    note = lambda c: dict(msg=c["msg"], repo=label(c["repo"]), day=f"{c['when'].day} {c['when']:%B}", lines=c["add"])
    order = sorted(days)
    gap = max(((b - a).days, a, b) for a, b in zip(order, order[1:])) if len(order) > 1 else None
    hours = collections.Counter(c["when"].hour for c in commits)
    weekdays = collections.Counter(c["when"].weekday() for c in commits)
    style, why = shipping_style(commits, days, longest)
    return dict(
        year=year, login=me["login"], name=(me["name"] or me["login"]).split()[0], commits=len(commits), days=len(days),
        streak=longest, bigNum=big_day.day, bigMonth=f"{big_day:%B}", bigCount=big_n, cal={f"{d.month}-{d.day}": n for d, n in days.items()},
        projects=[dict(name=label(f), commits=p["commits"], lines=p["lines"]) for f, p in ranked[:5]],
        projectCount=len(ranked), top=dict(name=label(top), commits=t["commits"], lines=t["lines"]),
        lines=sum(c["add"] for c in commits), langs=[[l, n] for l, n in langs.most_common(5)],
        first=note(first), heavy=note(heavy), hours=[hours[h] for h in range(24)], weekdays=[weekdays[d] for d in range(7)],
        gap=gap and dict(days=gap[0], start=f"{gap[1].day} {gap[1]:%B}", end=f"{gap[2].day} {gap[2]:%B}", back=days[gap[2]]),
        style=style, why=why)


HERE = pathlib.Path(__file__).resolve().parent
LATIN_EXT = "U+0100-02BA,U+02BD-02C5,U+02C7-02CC,U+02CE-02D7,U+02DD-02FF,U+0304,U+0308,U+0329,U+1D00-1DBF,U+1E00-1E9F,U+1EF2-1EFF,U+2020,U+20A0-20AB,U+20AD-20C0,U+2113,U+2C60-2C7F,U+A720-A7FF"


def font_css():
    """Mona Sans, embedded so the page works offline and as one file."""
    css = []
    for style in ("normal", "italic"):
        for subset in ("latin-ext", "latin"):
            data = base64.b64encode((HERE / "fonts" / f"mona-sans-{style}-{subset}.woff2").read_bytes()).decode()
            limit = f"unicode-range:{LATIN_EXT};" if subset == "latin-ext" else "unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+2000-206F,U+20AC,U+2122,U+2190-2193;"
            css.append(f'@font-face{{font-family:"Mona Sans";font-style:{style};font-weight:200 900;font-stretch:75% 125%;{limit}'
                       f"src:url(data:font/woff2;base64,{data}) format('woff2')}}")
    return "\n".join(css)


def render(data):
    page = (HERE / "template.html").read_text(encoding="utf-8")
    # "<" is escaped so that repo text can never close the script tag.
    return page.replace("/*FONTS*/", font_css()).replace("/*DATA*/", json.dumps(data).replace("<", "\\u003c"))


def main():
    ap = argparse.ArgumentParser(description="Turn your year on GitHub into a tap-through story.")
    ap.add_argument("--year", type=int, default=dt.date.today().year)
    ap.add_argument("--user", metavar="NAME", help="make one for another GitHub user, from public repos only")
    ap.add_argument("--public-only", action="store_true", help="leave private repos out, for a page you plan to share")
    ap.add_argument("--out", help="where to save the page (default: github-wrapped-YEAR.html)")
    ap.add_argument("--no-open", action="store_true", help="do not open the page when it is done")
    a = ap.parse_args()
    if not shutil.which("gh"):
        sys.exit("This needs the GitHub CLI. Install it from https://cli.github.com, then run: gh auth login")
    if subprocess.run(["gh", "auth", "token"], capture_output=True).returncode:
        sys.exit(SIGN_IN)
    try:
        person, is_you = find_person(a.user and a.user.lstrip("@"))
        # Never put a private repo you happen to share with someone on their page.
        public_only = a.public_only or not is_you
        me, repos, commits = collect(a.year, public_only, person, is_you)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        if "gh auth login" in str(e) or "HTTP 401" in str(e):
            sys.exit(SIGN_IN)
        sys.exit(f"GitHub did not answer as expected: {e}")
    if not commits:
        if not is_you:
            sys.exit(f"No public commits found for {me['login']} in {a.year}.")
        sys.exit(f"No commits found for {me['login']} in {a.year}."
                 " If that looks wrong, check that your commit email is added at https://github.com/settings/emails")
    data = summarise(a.year, me, repos, commits)
    out = pathlib.Path(a.out or f"github-wrapped-{'' if is_you else me['login'] + '-'}{a.year}.html").resolve()
    out.write_text(render(data), encoding="utf-8")
    print(f"{data['commits']} commits, {data['projectCount']} projects, {data['lines']} lines added.\nSaved {out}")
    if not public_only and any(repos[c["repo"]]["private"] for c in commits):
        print("This page names private repos. Use --public-only for one you plan to share.")
    if not a.no_open:
        webbrowser.open(out.as_uri())


if __name__ == "__main__":
    main()
