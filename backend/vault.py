"""The vault (Instinct's Vault, locally): saved logins in the system keyring, filled in by the backend.

A login is added from a terminal (`python vault.py add amazon.in`), never said aloud. An errand calls the vault's
sign_in tool (an MCP server this app serves) on a site's sign-in page; Nova asks the user by voice, and the backend
fills the username, password and 6-digit code itself over CDP, so the agent never sees them. A login is filled only
on an https page of the site it was saved for (the password-manager rule), and the password is cleared from the
page before the tool returns: Playwright's page snapshots show a typed password in plain text.

Errands share one browser profile that stays signed in (data_dir/browser-profile, denied to the agent). On a site
with a saved login the purchase guard refuses every paying step outright (hooks.py): the site may have a saved card.
"""

import asyncio
import base64
import getpass
import hashlib
import hmac
import json
import os
import struct
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit

import aiohttp
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from loguru import logger

from confirm import MONEY_WORDS, PAY_PAGE

APP = "voice-instinct"  # the keyring attribute every login carries
FILL_LIMIT = 30  # seconds one fill may take; the errand's browser tools wait meanwhile (hooks.py)
SETTLE = 4  # seconds after submitting before the password is cleared and the tool returns


# --- the keyring (secret-tool, libsecret) ---

def _secret_tool(*args, secret=None):
    try:
        r = subprocess.run(["secret-tool", *args], input=secret, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if args[0] == "search":  # it prints the attributes (the site) on stderr and the secret on stdout
        return r.stderr if r.returncode == 0 or not r.stderr.strip() else None
    return r.stdout if r.returncode == 0 else None


class Keyring:
    def save(self, site, entry):
        if _secret_tool("store", f"--label=Nova login: {site}", "app", APP, "site", site,
                        secret=json.dumps(entry)) is None:
            raise RuntimeError("the keyring refused it (is it unlocked?)")

    def get(self, site):
        out = _secret_tool("lookup", "app", APP, "site", site)
        try:
            return json.loads(out) if out else None
        except ValueError:
            return None

    def sites(self):
        """Every saved site. None when the keyring can't be read: not the same as having none (Vault.signed_in)."""
        out = _secret_tool("search", "--all", "app", APP)
        if out is None:
            return None
        return sorted({line.split("=", 1)[1].strip() for line in out.splitlines()
                       if line.startswith("attribute.site")})

    def remove(self, site):
        _secret_tool("clear", "app", APP, "site", site)


# --- matching and codes ---

def site_of(host, sites):
    """The saved site a page's host belongs to: the host itself or a parent domain (www.amazon.in -> amazon.in)."""
    host = (host or "").lower().rstrip(".")
    return next((s for s in sorted(sites, key=len, reverse=True) if host == s or host.endswith("." + s)), None)


_SECOND_LEVEL = {"co", "com", "net", "org", "gov", "ac", "edu", "res", "nic", "gen", "firm", "ind", "mil", "or", "ne", "go"}


def domain(host):
    """The host's registrable domain, near enough (shop.co.in for www.shop.co.in): only the no-pay rule uses it,
    where matching too much is the safe side."""
    parts = (host or "").lower().rstrip(".").split(".")
    n = 3 if len(parts) > 2 and len(parts[-1]) == 2 and parts[-2] in _SECOND_LEVEL else 2
    return ".".join(parts[-n:])


def https_site(url, sites):
    parts = urlsplit(url or "")
    return site_of(parts.hostname, sites) if parts.scheme == "https" else None


def totp(secret_b32, now=None, step=30, digits=6):
    """RFC 6238, as authenticator apps do it (SHA-1, 30 s, 6 digits)."""
    key = base64.b32decode(secret_b32.replace(" ", "").upper() + "=" * (-len(secret_b32.replace(" ", "")) % 8))
    mac = hmac.new(key, struct.pack(">Q", int((time.time() if now is None else now) // step)), hashlib.sha1).digest()
    o = mac[-1] & 15
    return str((struct.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF) % 10 ** digits).zfill(digits)


# --- filling the page over CDP ---

# Runs in an isolated world of the page's top frame (_world): the page can neither see it nor change the built-ins it
# uses, and a navigation ends it. Refuses unless the page itself is https on the saved site. Fills what this step of the sign-in
# shows (many sites ask for the username, then the password, then the code, on separate pages) and focuses the
# last field filled, for the Enter key that submits it. Where Enter would do nothing (no form with a submit button), it
# gives the place of the sign-in button, for a click.
_FILL = """(a) => {
  const h = location.hostname;
  if (location.protocol !== 'https:' || !(h === a.site || h.endsWith('.' + a.site))) return {error: 'wrong-site'};
  const shown = e => e.offsetParent !== null && !e.disabled && !e.readOnly;
  const inputs = [...document.querySelectorAll('input')].filter(shown);
  const words = e => [e.name, e.id, e.placeholder, e.getAttribute('aria-label'), e.autocomplete].join(' ');
  const pw = inputs.find(e => e.type === 'password');
  const code = inputs.find(e => e !== pw && (e.autocomplete === 'one-time-code' ||
    /\\b(otp|totp|2fa|mfa|one.?time|verification|auth\\w*.?code|security.?code)\\b/i.test(words(e))));
  const text = inputs.filter(e => ['text', 'email', 'tel', ''].includes(e.type) && e !== code);
  const user = text.find(e => /username|email/.test(e.autocomplete) || e.type === 'email')
    || text.find(e => /user|email|login|phone|mobile|account/i.test(words(e)))
    || (pw ? text.filter(e => e.compareDocumentPosition(pw) & Node.DOCUMENT_POSITION_FOLLOWING).pop() : null);
  const last = pw || (code && a.code ? code : null) || (user && a.username ? user : null);
  const wantsCode = !!code && !pw && !a.code;
  if (!last) return {filled: [], wantsCode};
  const submits = e => e.matches('button:not([type]), button[type=submit], input[type=submit], input[type=image]');
  const label = e => (e.innerText || e.value || e.getAttribute('aria-label') || e.alt || '').trim();
  const signsIn = e => /^(sign.?in|log.?in|submit|continue|next|verify|proceed)\\b/i.test(label(e))
    && !/google|apple|facebook|microsoft|github|sso/i.test(label(e));
  // The button Enter presses (a form's first submit button), or the one to click where Enter does nothing.
  const enters = last.form && [...last.form.querySelectorAll('button, input')].find(submits);
  let button = enters;
  for (let box = last.parentElement; box && !button; box = box.parentElement)
    button = [...box.querySelectorAll('button, input[type=button], input[type=submit], [role=button], a')]
      .find(e => e.offsetParent !== null && signsIn(e));
  if (a.look) return {button: button ? label(button) : ''};  // vault.py checks it isn't a paying button
  const set = (e, v) => {
    e.focus();
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(e, v);
    e.dispatchEvent(new Event('input', {bubbles: true}));
    e.dispatchEvent(new Event('change', {bubbles: true}));
  };
  const filled = [];
  if (user && a.username) { set(user, a.username); filled.push('username'); }
  if (pw) { set(pw, a.password); filled.push('password'); }
  if (code && a.code && !pw) { set(code, a.code); filled.push('code'); }
  last.focus();
  if (enters || !button) return {filled, wantsCode};
  button.scrollIntoView({block: 'center'});
  const r = button.getBoundingClientRect();
  return {filled, wantsCode, click: {x: r.x + r.width / 2, y: r.y + r.height / 2}};
}"""
# Clears every field still holding the password or the code (a failed sign-in leaves them on the page).
_CLEAR = """(a) => {
  let n = 0;
  for (const e of document.querySelectorAll('input')) {
    if (e.value && (e.value === a.password || e.value === a.code)) {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(e, '');
      e.dispatchEvent(new Event('input', {bubbles: true})); n++;
    }
  }
  return n;
}"""


async def _cdp(ws, method, params=None, _ids=iter(range(1, 10 ** 9))):
    i = next(_ids)
    await ws.send_json({"id": i, "method": method, "params": params or {}})
    async for msg in ws:
        d = msg.json()
        if d.get("method") == "Page.javascriptDialogOpening":  # alert("Wrong password") would hold the page for good
            await ws.send_json({"id": next(_ids), "method": "Page.handleJavaScriptDialog", "params": {"accept": False}})
        if d.get("id") == i:
            if "error" in d:
                raise RuntimeError(d["error"].get("message", method))
            return d.get("result", {})
    raise RuntimeError("the browser closed the connection")


async def _world(ws):
    """(url, context) of the page's top frame: its address as the browser has it, and an isolated world in it."""
    frame = (await _cdp(ws, "Page.getFrameTree"))["frameTree"]["frame"]
    made = await _cdp(ws, "Page.createIsolatedWorld", {"frameId": frame["id"], "worldName": "vault"})
    return frame["url"], made["executionContextId"]


async def _call(ws, fn, arg, context):
    r = await _cdp(ws, "Runtime.evaluate", {"expression": f"({fn})({json.dumps(arg)})", "returnByValue": True,
                                            "awaitPromise": True, "contextId": context})
    if "exceptionDetails" in r:
        raise RuntimeError("the page refused the script")
    return r.get("result", {}).get("value")


async def _enter(ws):
    for kind in ("keyDown", "keyUp"):
        await _cdp(ws, "Input.dispatchKeyEvent", {"type": kind, "key": "Enter", "code": "Enter",
                                                  "windowsVirtualKeyCode": 13, **({"text": "\r"} if kind == "keyDown" else {})})


async def _click(ws, at):
    for kind in ("mousePressed", "mouseReleased"):
        await _cdp(ws, "Input.dispatchMouseEvent", {"type": kind, "button": "left", "clickCount": 1, **at})


class NotASignIn(Exception):
    """The page's button would pay, buy or order: nothing was filled."""


async def _drop_page(endpoint, page_id):
    """A fill that never ended may have left the password on the page: a blank tab takes its place."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
        await (await s.put(f"{endpoint}/json/new?about:blank")).read()
        await (await s.get(f"{endpoint}/json/close/{page_id}")).read()


async def fill_page(ws_url, site, username, password, code, settle=SETTLE):
    """Fill this step of the sign-in on the page at ws_url, submit it, then clear the secrets. (filled, wants_code)."""
    secrets = {"password": password or "\0none", "code": code or "\0none"}
    async with aiohttp.ClientSession() as s, s.ws_connect(ws_url, max_msg_size=0) as ws:
        await _cdp(ws, "Page.enable")  # dialogs are reported, and closed by _cdp
        url, world = await _world(ws)  # read now: the page may have moved while the user was being asked
        if https_site(url, [site]) is None:
            return None, False
        args = {"site": site, "username": username, "password": password, "code": code}
        button = ((await _call(ws, _FILL, {**args, "look": True}, world)) or {}).get("button") or ""
        if PAY_PAGE.search(urlsplit(url).path) or MONEY_WORDS.search(button):  # our own Enter passes no purchase guard
            raise NotASignIn
        r = await _call(ws, _FILL, args, world)
        if not isinstance(r, dict) or r.get("error"):
            return None, False
        try:
            if r["filled"]:
                await (_click(ws, r["click"]) if r.get("click") else _enter(ws))
                await asyncio.sleep(settle)
        finally:  # whatever happened, the password never stays on a page the agent will snapshot
            for _ in range(3):
                try:
                    url, world = await _world(ws)
                    if any(x and x in unquote_plus(url) for x in (password, code)):  # a form that sends by GET
                        await _cdp(ws, "Page.navigate", {"url": f"https://{urlsplit(url).netloc}/"})
                        await asyncio.sleep(1)
                        await _cdp(ws, "Page.resetNavigationHistory")
                        continue
                    if not await _call(ws, _CLEAR, secrets, world):
                        break
                except RuntimeError:  # mid-navigation: the old page and its fields are gone
                    await asyncio.sleep(0.5)
        return r["filled"], r.get("wantsCode", False)


# --- the vault: the errand browser, the sign_in tool, the purchase-guard check ---

ADD_HINT = f"cd {Path(__file__).resolve().parent} && uv run python vault.py add {{site}}"


class Vault:
    def __init__(self, data_dir, bridge, launch, exe, keyring=None, fill=fill_page):
        """launch: debugbrowser.launch (with hide_env bound); exe: the headless Chromium, or None (no vault)."""
        self.profile = Path(data_dir) / "browser-profile"
        self.bridge, self._launch, self.exe = bridge, launch, exe
        self.keys, self._fill = keyring or Keyring(), fill
        self._browsers = {}  # session -> its browser
        self._answers = {}  # session -> {site: True (yes) or False (no)}: each is asked once per errand
        # Every site ever signed in to. Its cookies outlive a removed login and a locked keyring, so the no-pay rule does.
        self._used = Path(data_dir) / "vault-sites.json"

    async def open(self, sid):
        """The errand browser for this run: our Chromium on the shared, signed-in profile. None: not installed,
        or it would not start (the errand then gets the fresh-profile browser, without sign-in)."""
        if self.exe is None:
            return None
        try:
            self.profile.mkdir(parents=True, exist_ok=True, mode=0o700)
            b = await self._launch(self.exe, profile=self.profile)
        except Exception as e:
            logger.warning(f"vault browser did not start: {e!r}")
            return None
        self._browsers[sid] = b
        return b

    async def close(self, sid):
        self._answers.pop(sid, None)
        if b := self._browsers.pop(sid, None):
            await b.close()

    async def signed_in(self, url):
        """The page is on a site (any of its hosts, any scheme) with a saved login, or one Nova has signed in to."""
        host = urlsplit(url or "").hostname
        if not host:
            return False
        return domain(host) in {domain(s) for s in [*(await asyncio.to_thread(self.keys.sites) or []), *self._signed()]}

    def _signed(self):
        try:
            return json.loads(self._used.read_text())
        except (OSError, ValueError):
            return []

    def _remember(self, site):
        if site not in (have := self._signed()):
            part = self._used.with_suffix(".part")
            part.write_text(json.dumps(sorted([*have, site])))
            part.replace(self._used)

    async def sign_in(self, sid):
        b = self._browsers.get(sid)
        if b is None:
            return "Signing in isn't available in this errand's browser."
        async with aiohttp.ClientSession() as s, s.get(f"{b.endpoint}/json/list") as r:
            pages = [t for t in await r.json(content_type=None) if t.get("type") == "page"]
        want = self.bridge.page_of(sid)
        page = next((t for t in pages if want and t.get("url") == want), pages[0] if pages else None)
        if page is None:
            return "No page is open. Open the site's sign-in page first."
        url, sites = page.get("url", ""), await asyncio.to_thread(self.keys.sites)
        if sites is None:
            return "The saved logins can't be read (is the keyring unlocked, and secret-tool installed?). Stop and report that."
        site = https_site(url, sites)
        if site is None:
            host = urlsplit(url).hostname or url
            if urlsplit(url).scheme != "https" and site_of(host, sites):
                return "I only sign in on https pages. Open the site's https sign-in page."
            return (f"There is no saved login for {host}. Stop and report that the user can add one by running "
                    f"this in a terminal: {ADD_HINT.format(site=host.removeprefix('www.'))}")
        entry = await asyncio.to_thread(self.keys.get, site)
        if not entry:
            return f"The saved login for {site} could not be read (is the keyring unlocked?)."
        answers = self._answers.setdefault(sid, {})
        if site not in answers:
            answer = await self.bridge.ask(sid, "permission", f"sign in to {site} with your saved login "
                                           f"({entry.get('username', '')})", "vault_sign_in", {"site": site})
            answers[site] = answer == "allow"
        if not answers[site]:
            return "The user did not allow signing in. Don't try again in this errand."
        self._remember(site)  # before the fill: from here on it may be signed in
        code = totp(entry["totp"]) if entry.get("totp") else None
        self.bridge.filling.add(sid)  # no browser tool of this errand looks at the page meanwhile (hooks.py)
        try:
            filled, wants_code = await asyncio.wait_for(
                self._fill(page["webSocketDebuggerUrl"], site, entry.get("username"), entry.get("password"), code),
                FILL_LIMIT)
        except NotASignIn:
            return "This isn't a sign-in page: its button pays or orders, so nothing was filled. Open the site's sign-in page."
        except asyncio.TimeoutError:
            logger.warning(f"vault fill took too long ({sid[:8]}); its tab is closed")
            await _drop_page(b.endpoint, page.get("id"))
            return "The page stopped answering during sign-in, so its tab was closed. Open the sign-in page again."
        except Exception as e:
            logger.warning(f"vault fill failed ({sid[:8]}): {e!r}")
            return "Filling the sign-in failed. Take a snapshot and try sign_in once more."
        finally:
            self.bridge.filling.discard(sid)
        logger.info(f"vault: filled {filled} on {site} ({sid[:8]})")
        if filled is None:
            return "This page isn't on the saved site, so nothing was filled."
        if wants_code:
            return ("The site wants a code sent by text or email, which I can't fill. Stop and report that "
                    "sign-in needs that code.")
        if not filled:
            return "No sign-in fields on this page. Open the sign-in page, then call sign_in again."
        return (f"Filled {' and '.join(filled)} and pressed sign in. Take a snapshot to see if it worked: if "
                "the site asks for the next step (a password or a 6-digit code), call sign_in again.")


TOOL = {"name": "sign_in", "description": (
    "Sign in to the site open in the browser with the user's saved login: the vault fills and submits the "
    "username, password and 6-digit code itself (the user is asked first). Call it on the site's sign-in page, "
    "and again for each step it asks for. Never type a password or code yourself."),
    "inputSchema": {"type": "object", "properties": {}}}


def make_router(vault, token):
    """The vault's MCP server (Streamable HTTP, JSON replies), under /hook/ so the origin guard lets the claude CLI
    in (it sends no Origin, guard.py) and the hook token keeps everyone else out."""
    router = APIRouter()

    @router.api_route("/hook/{tok}/vault/{sid}", methods=["GET", "POST", "DELETE"])
    async def mcp(tok: str, sid: str, request: Request):
        if not hmac.compare_digest(tok.encode(), token.encode()):
            raise HTTPException(status_code=404)
        if request.method != "POST":
            return Response(status_code=405)  # no server-to-client stream
        msg = await request.json()
        if "id" not in msg:  # a notification
            return Response(status_code=202)
        method, ok = msg.get("method"), lambda result: JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "result": result})
        if method == "initialize":
            return ok({"protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-06-18"),
                       "capabilities": {"tools": {}}, "serverInfo": {"name": "vault", "version": "1"}})
        if method == "tools/list":
            return ok({"tools": [TOOL]})
        if method == "tools/call" and (msg.get("params") or {}).get("name") == "sign_in":
            try:
                text = await vault.sign_in(sid)
            except Exception as e:
                logger.error(f"vault sign_in failed: {e!r}")
                text = "Signing in failed."
            return ok({"content": [{"type": "text", "text": text}]})
        if method == "ping":
            return ok({})
        return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "unknown"}})

    return router


def with_vault(mcp_json, sid, port, token, runs_dir, wait=120):
    """The run's --mcp-config with the vault server added, written 0600 under runs/ (denied to the agent): its URL
    holds the hook token. wait: seconds a sign_in may take, the user's answer included (the claude CLI gives up on an
    HTTP tool after 60 s by itself). Returns the file's path."""
    servers = json.loads(mcp_json)
    servers["mcpServers"]["vault"] = {"type": "http", "url": f"http://127.0.0.1:{port}/hook/{token}/vault/{sid}",
                                    "timeout": int(wait * 1000)}
    Path(runs_dir).mkdir(parents=True, exist_ok=True)
    path = Path(runs_dir) / f"{sid}.mcp.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(servers))
    return str(path)


def main(argv):
    keys = Keyring()
    cmd, site = (argv + ["", ""])[:2]
    site = site.lower().removeprefix("https://").removeprefix("http://").split("/")[0].removeprefix("www.")
    if cmd == "add" and site:
        username = input(f"Username or email for {site}: ").strip()
        password = getpass.getpass("Password (not shown): ")
        secret = getpass.getpass("Authenticator secret, for 6-digit codes (Enter to skip): ").strip()
        entry = {"username": username, "password": password}
        if secret:
            try:
                print(f"Current code: {totp(secret)} (check it matches your authenticator app)")
            except ValueError:
                sys.exit("That isn't an authenticator secret (it's the base32 text behind the QR code).")
            entry["totp"] = secret
        keys.save(site, entry)
        print(f"Saved. Nova can now sign in to {site}.")
    elif cmd == "remove" and site:
        keys.remove(site)
        print(f"Removed {site}.")
    elif cmd == "list":
        sites = keys.sites()
        if sites is None:
            sys.exit("The keyring can't be read: is it unlocked, and is secret-tool installed?")
        print("\n".join(sites) or "No saved logins.")
    else:
        sys.exit("usage: python vault.py add <site> | remove <site> | list")


if __name__ == "__main__":
    main(sys.argv[1:])
