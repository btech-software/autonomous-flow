#!/usr/bin/env python3
"""Lead-side brick sync around each agent session (optional; README.md section 8). The agent never runs this.

Leader/follower: the lead posts bricks as Langfuse comments on the agent's session (its Langfuse session id).
A brick is one action and one check:

  B4 after B2, B3: <one action>
  check: <command> -> <pass condition>
  tries: 2
  why: <measured facts, the rule that explains them>

The agent logs every brick in reports/<task id>/BRICKS.md, one line per step:
  - B4 start | - B4 pass <numbers> | - B4 fail <numbers> | - B4 stuck <numbers, what was tried>

  langfuse_sync.py board --ws W --task task-<NN> --session ID...           write W/inputs/bricks-task-<NN>.md (the
                                                                           board); print how many are not done
  langfuse_sync.py push  --ws W --task task-<NN> --session ID --state S    post the agent's new BRICKS.md lines
  langfuse_sync.py watch --ws W --task task-<NN> --session ID... --state S board + push every --interval seconds
  langfuse_sync.py end   --ws W --task task-<NN> --session ID --state S    push, then post a session summary

--session lists the Langfuse session ids of the task's agent sessions; the last one is the current session, where
push and end post. --state is the lead's record of posted lines, a JSON file outside the workspace. Comments this
tool posts start with "[lead]". Credentials come only from the lead's environment: LANGFUSE_SYNC_URL and
LANGFUSE_SYNC_AUTH ("Basic <base64 of public-key:secret-key>"), or LANGFUSE_BASE_URL, LANGFUSE_PUBLIC_KEY and
LANGFUSE_SECRET_KEY. A Langfuse error goes to stderr and the exit code stays 0: a sync problem never stops a run.
"""
import argparse, base64, glob, hashlib, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone

LEAD = "[lead] "
HEAD = re.compile(r"^\s*(B\d+)\b(?:\s+after\s+([B\d,\s]+?))?\s*:", re.I)
TRIES = re.compile(r"^\s*tries\s*:\s*(\d+)", re.I | re.M)
STEP = re.compile(r"^-\s*(B\d+)\s+(start|pass|fail|stuck)\b\s*(.*)$", re.I)


def creds():
    url, auth = os.environ.get("LANGFUSE_SYNC_URL"), os.environ.get("LANGFUSE_SYNC_AUTH")
    if not (url and auth):
        url, pk, sk = (os.environ.get(k) for k in ("LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"))
        if not (url and pk and sk):
            raise RuntimeError("set LANGFUSE_SYNC_URL and LANGFUSE_SYNC_AUTH (or LANGFUSE_BASE_URL and the key pair)")
        auth = "Basic " + base64.b64encode(("%s:%s" % (pk, sk)).encode()).decode()
    return url.rstrip("/"), auth


def call(method, path, body=None):
    base, auth = creds()
    req = urllib.request.Request(base + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": auth, "User-Agent": "autonomous-flow-lead",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def comments(sid):
    out, page = [], 1
    while True:
        q = urllib.parse.urlencode({"objectType": "SESSION", "objectId": sid, "page": page, "limit": 100})
        d = call("GET", "/api/public/comments?" + q)
        out += d.get("data", [])
        if page >= (d.get("meta") or {}).get("totalPages", 1):
            return out
        page += 1


def bricks(sessions):
    """{id: (number, after[], tries, text, created)} from the leader's comments; a later comment with the same id
    replaces the earlier one (the leader's correction)."""
    out = {}
    for sid in sessions:
        for c in comments(sid):
            text = c.get("content", "").strip()
            m = HEAD.match(text)
            if not m:
                continue
            after = re.findall(r"B\d+", m.group(2) or "")
            t = TRIES.search(text)
            created = c.get("createdAt", "")
            if m.group(1) not in out or created > out[m.group(1)][4]:
                out[m.group(1)] = (int(m.group(1)[1:]), after, int(t.group(1)) if t else 2, text, created)
    return out


def steps(ws, task):
    """Every agent line, in file order: [(brick, state, rest, report)]."""
    out = []
    for rep in sorted(glob.glob(os.path.join(ws, "reports", task + "*", "BRICKS.md"))):
        for line in open(rep, errors="replace"):
            m = STEP.match(line.strip())
            if m:
                out.append((m.group(1).upper(), m.group(2).lower(), m.group(3), os.path.relpath(rep, ws)))
    return out


def status(bs, st):
    """Each brick's state: pass, stuck, fail k/n, start, ready, or waiting on <ids>."""
    last, fails = {}, {}
    for b, s, _rest, _rep in st:
        last[b] = s
        if s == "fail":
            fails[b] = fails.get(b, 0) + 1
    out = {}
    for b, (_num, after, tries, _text, _created) in bs.items():
        s = last.get(b)
        if s in ("pass", "stuck"):
            out[b] = s
        elif s == "fail":
            out[b] = "fail %d/%d" % (fails[b], tries)
        elif s == "start":
            out[b] = "start"
        else:
            wait = [a for a in after if last.get(a) != "pass"]
            out[b] = "waiting on " + ", ".join(wait) if wait else "ready"
    return out


def board(a):
    bs = bricks(a.session)
    out = os.path.join(a.ws, "inputs", "bricks-%s.md" % a.task)
    if not bs:
        if os.path.exists(out):
            os.remove(out)
        print(0)
        return
    sts = status(bs, steps(a.ws, a.task))
    order = sorted(bs, key=lambda b: bs[b][0])
    todo = [b for b in order if sts[b] not in ("pass", "stuck")]
    body = ["# Brick board for %s (the lead refreshes it every 2 minutes; %s UTC)" %
            (a.task, datetime.now(timezone.utc).strftime("%H:%M")), "",
            "Not done: " + (", ".join("%s (%s)" % (b, sts[b]) for b in todo) or "none: wait for the lead's next brick"),
            "Done: " + (", ".join("%s (%s)" % (b, sts[b]) for b in order if b not in todo) or "none"), "",
            "Take the lowest-numbered brick that is ready (or yours, started). Log `- B<n> start`, then `- B<n> pass <numbers>`",
            "or `- B<n> fail <numbers>` in reports/<task id>/BRICKS.md. After its tries, `- B<n> stuck <numbers, what you",
            "tried>` and never retry it. While any brick is not done, work only on bricks; with none ready, re-read this",
            "file every 2 minutes and do nothing else."]
    for b in order:
        body += ["", "## %s [%s]" % (b, sts[b]), "", bs[b][3]]
    tmp = out + ".tmp"
    open(tmp, "w").write("\n".join(body) + "\n")
    os.replace(tmp, out)
    print(len(todo))


def push(a, extra=None):
    sid = a.session[-1]
    p = a.state
    posted = set(json.load(open(p))) if os.path.exists(p) else set()
    new = []
    for b, s, rest, rep in steps(a.ws, a.task):
        k = hashlib.sha1(("%s|%s|%s|%s" % (rep, b, s, rest)).encode()).hexdigest()[:16]
        if k not in posted:
            posted.add(k)
            new.append("- %s %s %s" % (b, s, rest[:400]))
    if not new and not extra:
        return 0
    text = "\n".join(([extra] if extra else []) + ([LEAD + "agent steps:"] + new if new else []))
    project = call("GET", "/api/public/projects")["data"][0]["id"]
    call("POST", "/api/public/comments", {"projectId": project, "objectType": "SESSION", "objectId": sid,
                                          "content": text[:5000]})
    json.dump(sorted(posted), open(p, "w"))
    return len(new)


def end(a):
    bs = bricks(a.session)
    sts = status(bs, steps(a.ws, a.task)) if bs else {}
    summary = LEAD + "%s session ended %s. Bricks: %s" % (
        a.task, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), ", ".join("%s %s" % (b, sts[b]) for b in sorted(bs, key=lambda b: bs[b][0])) or "none")
    n = push(a, extra=summary)
    print("posted the session summary and %d agent step(s)" % n)


def watch(a):
    while True:
        for f in (lambda: board(a), lambda: push(a)):
            try:
                f()
            except (urllib.error.URLError, OSError, RuntimeError, KeyError, ValueError) as e:
                print("langfuse_sync watch: %s" % e, file=sys.stderr)
        sys.stdout.flush()
        time.sleep(a.interval)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["board", "push", "watch", "end"])
    ap.add_argument("--ws", required=True)
    ap.add_argument("--task", required=True)
    ap.add_argument("--session", action="append", required=True, help="Langfuse session id; repeat, current last")
    ap.add_argument("--state", help="the lead's record of posted lines (JSON, outside the workspace)")
    ap.add_argument("--interval", type=int, default=120)
    a = ap.parse_args()
    try:
        {"board": board, "push": lambda x: print(push(x)), "watch": watch, "end": end}[a.cmd](a)
    except (urllib.error.URLError, OSError, RuntimeError, KeyError, ValueError) as e:
        print("langfuse_sync %s: %s" % (a.cmd, e), file=sys.stderr)
        if a.cmd == "board":
            print(0)


if __name__ == "__main__":
    main()
