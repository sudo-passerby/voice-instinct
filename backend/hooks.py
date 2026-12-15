"""Claude Code hook receiver: records events and relays permission requests to the user."""

import asyncio
import hmac
import json
import os
import re
import secrets
import stat
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from loguru import logger

from confirm import MONEY_WORDS, names_a_cancellation
from debugbrowser import _texts, page_url

_EVENTS = ("PermissionRequest", "Stop", "SessionEnd", "SessionStart")
# A browser step that may spend money or commit the user always goes to the user first (PreToolUse), whatever
# auto mode's classifier would say: matched on the element's text, the form's field names and the page's URL.
# browser_type and browser_press_sequentially only when they submit (press Enter after); accepting a site's own
# dialog (confirm("Pay ₹…?")) always asks, since its text is not in the tool input; browser_evaluate is denied
# outright (autonomy.py). The hook sees every browser tool: one asked to write a file (filename=) is refused, since
# Playwright MCP writes it from outside the sandbox, over the page snapshots this guard reads if it likes.
PRE_TOOL_MATCHER = "^mcp__browser__"
_GATED = re.compile("^mcp__browser__browser_(click|fill_form|press_key|type|press_sequentially|keydown"
                    "|select_option|handle_dialog|drag)$")  # browser_drop is denied (autonomy.py)
# The tools whose response carries a page snapshot (Response.setIncludeSnapshot / setIncludeFullSnapshot in
# Playwright MCP 0.0.83's coreBundle.js): only their "### Snapshot" link is the page's.
_SNAPSHOTTING = {f"mcp__browser__browser_{t}" for t in (
    "snapshot", "click", "drag", "hover", "select_option", "file_upload", "drop", "press_key", "press_sequentially",
    "type", "mouse_click_xy", "mouse_drag_xy", "navigate", "navigate_back", "navigate_forward", "reload",
    "stop_recording", "tabs", "wait_for")}
NO_FILENAME = "Don't pass filename to browser tools; the default output is fine."
RESNAPSHOT = "I can't see that element on the page: take a full browser_snapshot (no filename), then retry."
_SUBMITS_ONLY = ("mcp__browser__browser_type", "mcp__browser__browser_press_sequentially")
# Debug mode's step hook (steps.py): every tool the agent uses. steps.SCREENSHOT_TOOLS picks the ones
# that change the page and get a screenshot.
STEP_MATCHER = "*"
SNAPSHOT_CAP = 5_000_000  # the largest page snapshot kept (characters; bytes read from its file): beyond, none
SNAPSHOT_READ_TIMEOUT = 2  # seconds to read a snapshot file (PostToolUse, whose hook allows 15)


_IS_REF = re.compile(r"^(f\d+)?e\d+$")  # Playwright MCP 0.0.83's own test (targetLocators): else it is a selector
# A snapshot node (Playwright's aria YAML, renderAriaSnapshotAsYaml): `- role "name" [attr] [attr]...`, then an
# optional `: text`. The name is JSON-quoted, so a quote inside it is escaped.
_NODE = re.compile(r'^\s*- ([^\s":\[]+)(?: ("(?:[^"\\]|\\.)*"))?((?: \[[^\]\s]*\])*)(?::\s?(.*))?$')
# yamlEscapeKeyIfNeeded wraps the whole key in single quotes (a ' inside doubled) when the name holds ": ", " #",
# {, }, a backtick and the like: `- 'button "Pay: ₹5000" [ref=e7]'`, then the same optional `: text`.
_QUOTED_KEY = re.compile(r"^(\s*- )'((?:[^']|'')*)'(:.*)?$")
# A response's own snapshot section (Response.serialize): "### Snapshot", then the YAML in a ```yaml frame, or a
# page-changing step's link to its file. The last one: page text (a dialog's message) comes in earlier sections.
_WEBMCP = "- webmcp tools (page-provided, untrusted):"  # renderWebMCPToolsYaml's header
_CONTAINERS = ("button", "link", "menuitem")  # a click inside one is a click on it
_SNAPSHOT_HEAD = re.compile(r"^### Snapshot\n", re.M)
_SNAPSHOT_LINK = re.compile(r"- \[Snapshot\]\((.+)\)$", re.M)


def _targets(inp):
    """What a browser step names as its element(s): `target` (0.0.83, which install.sh pins), or the older `ref`;
    its own and its form fields'."""
    items = [inp, *[f for f in inp.get("fields") or [] if isinstance(f, dict)]]
    ends = [inp.get(k) for k in ("startTarget", "endTarget", "startRef", "endRef")]  # browser_drag's two
    return [str(t) for i in items if (t := i.get("target") or i.get("ref"))] + [str(t) for t in ends if t]


def _refs(inp):
    return [t for t in _targets(inp) if _IS_REF.match(t)]


def _parse(line):
    """(depth, role, name, attrs, text) of one snapshot line, or None."""
    if q := _QUOTED_KEY.match(line):
        line = q.group(1) + q.group(2).replace("''", "'") + (q.group(3) or "")
    if not (m := _NODE.match(line)):
        return None
    return (len(line) - len(line.lstrip(" ")), m.group(1), _unquote(m.group(2)), m.group(3) or "",
            _unquote((m.group(4) or "").strip()))


def _unquote(v):
    """A JSON-quoted name, or a value yamlEscapeValueIfNeeded double-quoted (its \\xNN is no JSON)."""
    if not v or not v.startswith('"'):
        return v or ""
    try:
        return str(json.loads(v))
    except ValueError:
        return v[1:-1]


def _judged(lines, i):
    """(role, name, text) of lines[i] with its subtree, every following line indented deeper: a nameless node is
    named by its children's names and text ("button [ref=e3]:" over "- text: Place order"); /url and the like
    (and a named node's children) go in its text. All of it is judged."""
    depth, role, name, _, text = lines[i]
    names, rest = [], [text] if text else []
    for line in lines[i + 1:]:
        if line is None:
            continue
        if line[0] <= depth:
            break
        kid_role, kid_name, kid_text = line[1], line[2], line[4]
        if kid_role.startswith("/"):  # a property: /url, /placeholder
            rest.append(kid_text)
        else:
            names += [x for x in (kid_name, kid_text) if x]
    if name:
        return role, name, " ".join(rest + names)
    return role, " ".join(names), " ".join(rest)


def snapshot_nodes(snapshot, ref):
    """The node whose own attributes hold [ref=<ref>], then its nearest enclosing button, link or menuitem if it
    has one, each as (role, name, text) with its subtree; or None. A "[ref=...]" inside a node's quoted name or
    its text is page content, never taken for the node's ref. A page's own WebMCP tools, listed first and
    untrusted (a description can hold newlines), are never nodes: the snapshot proper follows the last blank line,
    which the aria YAML itself never has. --no-webmcp (autonomy.py) leaves them out anyway."""
    snapshot = snapshot or ""
    if snapshot.startswith(_WEBMCP):
        snapshot = snapshot.rsplit("\n\n", 1)[1] if "\n\n" in snapshot else ""
    want = f"ref={ref}"
    lines = [_parse(line) for line in snapshot.split("\n")]  # Playwright joins with \n only: never U+0085...
    for i, line in enumerate(lines):
        if line is None or want not in re.findall(r"\[([^\]]*)\]", line[3]):
            continue
        found, depth = [_judged(lines, i)], line[0]
        for j in range(i - 1, -1, -1):  # up through its ancestors
            if lines[j] is None or lines[j][0] >= depth:
                continue
            depth = lines[j][0]
            if lines[j][1] in _CONTAINERS:
                found.append(_judged(lines, j))
                break
        return found
    return None


def snapshot_node(snapshot, ref):
    """(role, name, text) of the node whose own attributes hold [ref=<ref>], with its subtree, or None."""
    return (snapshot_nodes(snapshot, ref) or [None])[0]


def _read_snapshot(path):
    """A snapshot file's text. Never follows a symlink and never waits on a FIFO or a device: only a regular file
    is read, and one over SNAPSHOT_CAP is refused."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"not a regular file: {path}")
        data = b""
        while len(data) <= SNAPSHOT_CAP and (chunk := os.read(fd, SNAPSHOT_CAP + 1 - len(data))):
            data += chunk
    finally:
        os.close(fd)
    if len(data) > SNAPSHOT_CAP:
        raise OSError(f"snapshot over {SNAPSHOT_CAP} bytes: {path}")
    return data.decode("utf-8", errors="replace")


def _real_name(node):
    """`button "Pay ₹5000"`: the role and accessible name (or its text), as said in the question."""
    role, name, text = node
    return f'{role} "{name[:120]}"' if name else f"{role}: {text[:80]}" if text else role


def hook_response(decision):
    if decision == "allow":
        d = {"behavior": "allow"}
    elif decision == "deny":
        d = {"behavior": "deny", "message": "The user declined this action by voice."}
    else:
        return {}  # no decision: Claude falls back to its normal behavior
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": d}}


def pre_tool_response(decision, reason="The user did not approve this step by voice."):
    if decision == "allow":
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def _browser_target(inp):
    """What a browser step acts on, as its tool input names it. Never typed text or form values."""
    fields = [str(f.get("name")) for f in inp.get("fields") or [] if isinstance(f, dict) and f.get("name")]
    selectors = [t for t in _targets(inp) if not _IS_REF.match(t)]  # a selector is the agent's own words too
    words = (inp.get("element"), inp.get("startElement"), inp.get("endElement"), *fields, *selectors, inp.get("key"))
    return " ".join(str(x) for x in words if x)


def describe(tool_name, tool_input, page=None, real=None):
    inp = tool_input if isinstance(tool_input, dict) else {"input": tool_input}
    if tool_name == "mcp__browser__browser_handle_dialog":  # the dialog's own text never reaches the hook
        return "accept a pop-up the site opened" + (f" on {page}" if page else "") + (
            f", answering {str(inp['promptText'])[:80]!r}" if inp.get("promptText") else "") + " (it may confirm a payment)"
    if str(tool_name).startswith("mcp__browser__") and (inp.get("element") or inp.get("fields") or inp.get("key")
                                                       or _targets(inp)):
        # The element text is the agent's own description: give the page ref it really targets as well.
        own = inp.get("target") or inp.get("ref")
        notes = [f"ref {own}"] if own and _IS_REF.match(str(own)) else []
        if real:  # the page's own name for what it targets, from the latest snapshot
            notes.append(f"on the page: {'; '.join(real)}")
        ref = f" ({', '.join(notes)})" if notes else ""
        detail = f"{_browser_target(inp)}{ref}" + (f" on {page}" if page else "")
        return f"{str(tool_name).removeprefix('mcp__browser__')}: {detail}"
    detail = (inp.get("command") or inp.get("file_path") or inp.get("path") or inp.get("url")
              or inp.get("query") or json.dumps(inp, default=str)[:200])
    return f"{tool_name}: {detail}"


_PAY_PAGE = re.compile(r"/(cart|basket|bag|checkout|payments?|pay|billing|buy|place-?order|order/?(new|review|confirm))\b", re.I)
_GO_ON = re.compile(r"^\W*(submit|continue|confirm|proceed|next|done|ok|yes|place|complete|finish)\b", re.I)


def _goes_on(tool, inp, nodes):
    """Enter, a submitted text box, or a click on a button whose name only says "go on"."""
    if str(tool).endswith(("_press_key", "_keydown")):
        return str(inp.get("key", "")).lower() in ("enter", "numpadenter", "return", " ", "space")
    return bool(inp.get("submit")) or any(_GO_ON.search(n[1] or n[2] or "") for n in nodes)


# A site with a saved login is signed in to in the errand browser (vault.py), and may have a saved card: no paying
# step goes ahead there at all, asked or not, until Nova pays with one-time cards (#7).
SIGNED_IN_NO_PAY = ("You're signed in to this site and it may charge a saved card, so Nova never pays here. Stop "
                    "and report the page link, what you chose and the total.")


class HookBridge:
    def __init__(self, registry, relay, permission_timeout=90, signed_in=None):
        """signed_in: async (url) -> True when the page is on a site with a saved login (vault.Vault.signed_in)."""
        self.reg, self.relay, self.timeout, self.signed_in = registry, relay, permission_timeout, signed_in
        self._waiters: dict[int, asyncio.Future] = {}
        self.filling: set[str] = set()  # sessions whose page the vault is filling right now (vault.sign_in)
        self._pages: dict[str, str] = {}  # session -> the page its browser last reported (PostToolUse)
        self._snapshots: dict[str, str] = {}  # session -> its latest full page snapshot's text
        self._roots: dict[str, Path] = {}  # session -> the errand folder delegate made for its run (register_run)

    def register_run(self, session_id, workdir):
        """The folder this session's run works in, as delegate made it (None: the run ended). Only its
        .playwright-mcp snapshots are ever read; never a folder a hook payload names."""
        if workdir is None:
            self._roots.pop(session_id, None)
        else:
            self._roots[session_id] = Path(workdir)

    def page_of(self, session_id):
        """The page this session's browser last reported (note_page), or None."""
        return self._pages.get(session_id)

    def resolve(self, qid, decision):
        fut = self._waiters.get(qid)
        if fut is None or fut.done():
            return False
        fut.set_result(decision)
        return True

    def expire_session(self, session_id):
        """Release hooks still waiting on this session (its run ended or was stopped)."""
        self._pages.pop(session_id, None)
        self._snapshots.pop(session_id, None)
        for qid, fut in list(self._waiters.items()):
            q = self.reg.get_question(qid)
            if q and q["session_id"] == session_id and not fut.done():
                fut.set_result(None)

    async def on_permission_request(self, p):
        sid = p["session_id"]
        logger.info(f"hook PermissionRequest ({sid[:8]})")
        self.reg.upsert_session(sid, cwd=p.get("cwd"))
        self.reg.add_event(sid, "PermissionRequest", p)
        return hook_response(await self.ask(sid, "permission", describe(p.get("tool_name"), p.get("tool_input")),
                                            p.get("tool_name"), p.get("tool_input")))

    async def note_page(self, p):
        """PostToolUse: remember the page the errand browser is on and its latest snapshot, for on_pre_tool_use."""
        sid = p.get("session_id")
        if not sid or not str(p.get("tool_name", "")).startswith("mcp__browser__"):
            return
        texts = list(_texts(p.get("tool_response")))
        url, before = page_url(texts), self._pages.get(sid)
        if url:
            self._pages[sid] = url
        inp = p.get("tool_input") if isinstance(p.get("tool_input"), dict) else {}
        snapshot_tool = p.get("tool_name") == "mcp__browser__browser_snapshot"
        if snapshot_tool and (inp.get("target") or inp.get("depth") is not None):
            if url and url != before:  # a part of a new page: the old page's names no longer hold
                self._snapshots.pop(sid, None)
            return  # a part of the same page: the full snapshot stored stays
        inline = link = None
        if heads := [(t, m) for t in texts for m in _SNAPSHOT_HEAD.finditer(t)]:
            t, m = heads[-1]
            body = t[m.end():]
            if body.startswith("```yaml\n") and snapshot_tool:  # console text and other tools are never the page
                inline = body[8:].split("\n```")[0]
            elif (lm := _SNAPSHOT_LINK.match(body)) and p.get("tool_name") in _SNAPSHOTTING:
                link = lm.group(1)
        if link:  # a page-changing step: its page-*.yml, read now, before anything could rewrite it
            inline = await self._read_link(sid, link)
        if inline is not None and len(inline) <= SNAPSHOT_CAP:
            self._snapshots[sid] = inline
        elif inline is not None or link:  # too big, or a file it may not read: never an older snapshot's names
            self._snapshots.pop(sid, None)
        elif url:
            self._snapshots.pop(sid, None)  # a new page and no snapshot of it: never say the old page's names

    @staticmethod
    def _snapshot_file(link, root):
        """The linked snapshot file, only a regular file in <root>/.playwright-mcp: Playwright MCP writes it
        there (its cwd is the run's folder) and the sandbox denies that folder to the agent (autonomy.py); any
        other .yml the agent could have written. ponytail: its tmpdir fallback (cwd not writable) is not followed;
        a ref is then refused until the agent takes a full browser_snapshot (inline)."""
        if root is None:
            return None
        try:
            root = Path(root).resolve()
            f = (root / link).resolve()  # a symlink resolves to where it points, so one out is refused
            ok = f.suffix == ".yml" and f.is_relative_to(root / ".playwright-mcp") and f.is_file()
        except (OSError, ValueError, RuntimeError):
            return None
        return f if ok else None

    async def _read_link(self, sid, link):
        """The linked snapshot file's text (the hook runs outside the sandbox), off the event loop; None if it is
        not one to trust or can't be read in time."""
        if not (f := self._snapshot_file(link, self._roots.get(sid))):
            return None
        try:
            return await asyncio.wait_for(asyncio.to_thread(_read_snapshot, f), SNAPSHOT_READ_TIMEOUT)
        except (OSError, TimeoutError) as e:
            logger.warning(f"snapshot not read ({sid[:8]}): {e!r}")
            return None

    async def on_pre_tool_use(self, p):
        """A click, form fill or key press that may pay, buy, order or book asks the user first. Otherwise no
        decision: Claude Code goes on as usual. A browser tool asked to write a file, or a step on an element the
        guard can't see on the page, is refused with what to do instead."""
        sid, inp = p.get("session_id"), p.get("tool_input") if isinstance(p.get("tool_input"), dict) else {}
        tool = p.get("tool_name")
        if sid in self.filling:  # the password is on the page for these few seconds
            return pre_tool_response(None, "The vault is signing in on this page. Wait for sign_in to return, then go on.")
        if "filename" in inp:
            return pre_tool_response(None, NO_FILENAME)
        if not _GATED.match(str(tool)):
            return {}
        if tool in _SUBMITS_ONLY and not inp.get("submit"):
            return {}  # text in a box commits nothing; submitting it is a key press
        if tool == "mcp__browser__browser_handle_dialog" and not inp.get("accept"):
            return {}  # dismissing a dialog commits nothing
        page = self._pages.get(sid)
        dialog = tool == "mcp__browser__browser_handle_dialog"
        # `element` is written by the agent: judge the line the page itself has for each ref. A ref with none (no
        # snapshot kept, or not on it) can't be judged: refused, and the agent told how to let it be.
        found = [snapshot_nodes(self._snapshots.get(sid), r) for r in _refs(inp)]
        if None in found:
            logger.info(f"hook PreToolUse: a ref not on the page's snapshot, refused ({str(sid)[:8]})")
            return pre_tool_response(None, RESNAPSHOT)
        nodes = [n for f in found for n in f]  # each ref's node, then the button or link it is inside
        if self.signed_in and _PAY_PAGE.search(urlsplit(page or "").path) and _goes_on(tool, inp, nodes) \
                and await self.signed_in(page):  # Enter, or a plain "Submit", on a cart or checkout page
            logger.info(f"hook PreToolUse: a step on a signed-in site's checkout, refused ({str(sid)[:8]})")
            return pre_tool_response(None, SIGNED_IN_NO_PAY)
        if not (dialog or MONEY_WORDS.search(" ".join([_browser_target(inp), page or "",
                                                         *(" ".join(n) for n in nodes)]))):
            return {}
        if not sid:  # no session to ask in
            return pre_tool_response(None)
        # Inside a button or link: that one's name ("Cancel subscription", not its icon's). No node: none.
        target = found[0][-1] if found else None
        name = (target[1] or target[2]) if target else ""
        # Only a cancellation may still be asked on a signed-in site: one target, by its real name, never a dialog.
        cancels = len(found) == 1 and not dialog and names_a_cancellation(name)
        if self.signed_in and not cancels and await self.signed_in(page):
            logger.info(f"hook PreToolUse: a paying step on a signed-in site, refused ({sid[:8]})")
            return pre_tool_response(None, SIGNED_IN_NO_PAY)
        logger.info(f"hook PreToolUse: a purchase-like step ({sid[:8]})")
        self.reg.upsert_session(sid, cwd=p.get("cwd"))
        self.reg.add_event(sid, "PreToolUse", p)
        real = [_real_name(n) for n in nodes]
        # The real target's name, the page's own when the snapshot knows it, for relay: only a target that cancels
        # or stops lets "yes, cancel it" approve (confirm.names_a_cancellation). Never sent back to Claude.
        # No node: "" (no cancel question), never the agent's own `element`.
        return pre_tool_response(await self.ask(sid, "permission", describe(p.get("tool_name"), inp, page, real),
                                                p.get("tool_name"), {**inp, "_target_name": name}))

    async def ask(self, sid, kind, prompt, tool_name=None, tool_input=None):
        """Put a question to the user through the relay and wait for its answer (what answer_question resolved
        it with), or None if it timed out or was released. The same question delivered twice is asked once."""
        qid = self.reg.add_question(sid, kind, prompt, tool_name, tool_input)
        fut = self._waiters.get(qid)
        first = fut is None
        decision = None
        timed_out = False
        try:
            if first:
                fut = self._waiters[qid] = asyncio.get_running_loop().create_future()
                self.reg.set_state(sid, "waiting_input")
                await self.relay.raise_question(qid)
            decision = await asyncio.wait_for(asyncio.shield(fut), self.timeout)
        except asyncio.TimeoutError:
            decision, timed_out = None, True
        finally:  # also runs on cancellation or a relay failure: never leave a zombie question
            if first:  # only the first delivery closes the question
                self._waiters.pop(qid, None)
                self.reg.resolve_question(qid, "answered" if decision else "expired", decision)
                s = self.reg.get_session(sid)
                if s and s["state"] == "waiting_input":  # do not resurrect an ended session
                    # A folder question comes before its run starts (delegate.py), so no run is going yet.
                    self.reg.set_state(sid, "idle" if kind == "folder" else "running")
                self.relay.question_closed(qid, expired=timed_out)
                if not fut.done():
                    fut.set_result(decision)
        return decision

    async def on_event(self, event, p):
        sid = p.get("session_id")
        if not sid:
            return {}
        self.reg.upsert_session(sid, cwd=p.get("cwd"))
        self.reg.add_event(sid, event, p)
        if event == "Stop":
            self.reg.set_state(sid, "idle")
        elif event == "SessionEnd":
            self.reg.set_state(sid, "ended", end_reason=p.get("reason"))
        elif event == "SessionStart":
            self.reg.set_state(sid, "running")
        return {}


def make_router(bridge, token, steps=None, budget=None):
    router = APIRouter()

    @router.post("/hook/{tok}/{event}")
    async def hook(tok: str, event: str, request: Request):
        if not hmac.compare_digest(tok.encode(), token.encode()):  # str form raises on non-ASCII
            raise HTTPException(status_code=404)
        # The purchase guard fails closed: a step it could not judge is denied, never let through.
        failed = pre_tool_response(None) if event == "PreToolUse" else {}
        try:
            payload = await request.json()
        except Exception:
            return failed
        try:
            if event == "PreToolUse":
                return await bridge.on_pre_tool_use(payload)
            if event == "PostToolUse":  # debug mode's step record (steps.py), then the time budget (budget.py)
                await bridge.note_page(payload)
                if steps:
                    await steps.on_step(payload)
                return budget.on_step(payload) if budget else {}
            if event == "PermissionRequest" and payload.get("session_id"):
                return await bridge.on_permission_request(payload)
            return await bridge.on_event(event, payload)
        except Exception as e:  # never let a bridge bug break the user's Claude session
            logger.error(f"hook {event} failed: {e!r}")
            return failed

    return router


_TOKEN = re.compile(r"/hook/[^/?\s]+")  # with or without an event after it


def hide_hook_tokens(record):
    """Logging filter for uvicorn's access log: keep hook calls (a refused one must be visible) but
    blank out the secret token in their URL."""
    if isinstance(record.args, tuple):
        record.args = tuple(_TOKEN.sub("/hook/…", a) if isinstance(a, str) else a for a in record.args)
    elif "/hook/" in str(record.msg):
        record.msg = _TOKEN.sub("/hook/…", str(record.msg))
    return True


def load_token(path):
    p = Path(path)
    if p.exists():
        p.chmod(0o600)  # someone may have loosened it
        return p.read_text().strip()
    p.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(32)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok)
    return tok


def write_run_settings(directory, session_id, token, port, hook_timeout=100, extra=None):
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    url = f"http://127.0.0.1:{port}/hook/{token}"
    hooks = {e: [{"hooks": [{"type": "http", "timeout": hook_timeout, "url": f"{url}/{e}"}]}] for e in _EVENTS}
    # Every run: the time budget answers through it, and in debug mode it also drives the step record.
    # 15 s: a debug screenshot is capped at 10 (steps.SHOT_TIMEOUT).
    hooks["PostToolUse"] = [{"matcher": STEP_MATCHER,
                             "hooks": [{"type": "http", "timeout": 15, "url": f"{url}/PostToolUse"}]}]
    hooks["PreToolUse"] = [{"matcher": PRE_TOOL_MATCHER,  # waits for the user, like PermissionRequest
                            "hooks": [{"type": "http", "timeout": hook_timeout, "url": f"{url}/PreToolUse"}]}]
    path = d / f"{session_id}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # the URL holds the token
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps({"hooks": hooks, **(extra or {})}))  # extra: sandbox + deny rules
    return str(path)
