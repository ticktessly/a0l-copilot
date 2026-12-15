"""Muse as a provider: sign in with a device code, exchange the GitHub token
for a short-lived Copilot token, models over chat completions.

It brings the provider `copilot`, and serves any provider with `"api": "copilot"`.
The GitHub token is kept in `.env` like API keys; the Copilot token is exchanged
per process and cached in memory until it runs out.
"""

import asyncio
import json
import time
import urllib.error
import urllib.request

from core import config
from core.extensions import Call, after, before, extensible

from extensions import llm
from extensions.input import Box, draw, run


PRESET = {
    "title": "GitHub Copilot",
    "description": "GitHub Copilot subscription",
    "url": "https://api.githubcopilot.com",
    "api": "copilot",
    "key": "",
}
AUTH = "https://github.com"
CLIENT = "Iv1.b507a08c87ecfe98"  # VS Code's Copilot Chat client: the exchange accepts only tokens of allowlisted apps, and personal access tokens never
TOKEN_URL = "https://api.github.com/copilot_internal/v2/token"
HEADERS = {  # the editor identity every Copilot request carries; without it the API answers 403
    "User-Agent": "GitHubCopilotChat/0.31.0",
    "Editor-Version": "vscode/1.104.0",
    "Editor-Plugin-Version": "copilot-chat/0.31.0",
    "Copilot-Integration-Id": "vscode-chat",
    "X-GitHub-Api-Version": "2025-04-01",
    "Openai-Intent": "conversation-panel",
}
TOKEN = "COPILOT_GITHUB_TOKEN"
SIGN_IN = "Not signed in to Muse. Run /provider and choose it again."
exchanged: dict = {}  # the GitHub token -> its Copilot token, when it runs out, and the host it named
auto_sessions: dict = {}  # the GitHub token -> Auto's session: its token, the model it picked, when it runs out
AUTO_VERSION = "2026-08-01"  # the X-GitHub-Api-Version POST /auto takes; another is a 404
TIERS = ("efficiency", "balance", "intelligence")  # the routing profiles POST /auto takes, cheapest first; `fast` is inline chat's, not offered


def post(url: str, values: dict) -> dict:
    """The JSON answer to values posted as JSON; blocks."""
    request = urllib.request.Request(url, json.dumps(values).encode(),
                                     {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "a0lite"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


@extensible
async def login() -> bool:
    """Show the address and the code to sign in with and wait until that is done; False when the dialog is left."""
    device = await asyncio.to_thread(post, f"{AUTH}/login/device/code", {"client_id": CLIENT, "scope": "read:user"})
    url = device.get("verification_uri_complete") or device["verification_uri"]
    box = Box(label=f"Open {url} and enter the code {device['user_code']}", choices=[], note="Waiting for you to sign in...")

    async def wait() -> None:
        try:
            interval, until, token = device["interval"], time.monotonic() + device.get("expires_in", 900), None
            while not token:
                if time.monotonic() > until:
                    raise TimeoutError("the code is no longer valid. Leave with Esc and choose the provider again")
                await asyncio.sleep(interval)
                try:
                    answer = await asyncio.to_thread(post, f"{AUTH}/login/oauth/access_token",
                                                     {"client_id": CLIENT, "device_code": device["device_code"],
                                                      "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
                except urllib.error.HTTPError as e:
                    answer = json.loads(e.read())  # GitHub answers pending polls with an error status and the reason in the body
                if answer.get("access_token"):
                    token = answer["access_token"]
                elif answer.get("error") == "slow_down":
                    interval += 5
                elif answer.get("error") not in (None, "authorization_pending"):
                    raise RuntimeError(answer.get("error_description") or answer["error"])
            config.set_env(TOKEN, token)
            exchanged.clear()
            box.finished.set_result("done")
        except Exception as e:
            box.note = f"Error: {e}"
            draw(box)

    waiting = asyncio.create_task(wait())
    try:
        return bool(await run(box))
    finally:
        waiting.cancel()


@after("extensions.model.choose_provider")
async def sign_in(call: Call) -> None:
    """Choosing the provider in the dialog signs in, unless the user keeps a sign-in that is there."""
    if call.exception or not call.result or llm.providers()[call.result].api != "copilot":
        return
    answer = "again"
    if config.env().get(TOKEN):
        choices = [("keep", "Stay signed in"), ("again", "Sign in again")]
        answer = await run(Box(label="Signed in to Muse", choices=choices))
    if not answer or answer == "again" and not await login():
        call.result = None


@extensible
def exchange(github: str) -> dict:
    """Trade a GitHub token for a Copilot token; the answer, with its host and when it runs out. Kept until a minute before."""
    kept = exchanged.get(github)
    if kept and kept["expires_at"] > time.time() + 60:
        return kept
    request = urllib.request.Request(TOKEN_URL, headers={"Authorization": f"token {github}", "Accept": "application/json", **HEADERS})
    with urllib.request.urlopen(request, timeout=30) as response:
        kept = json.load(response)
    exchanged[github] = kept
    return kept


@before("extensions.llm.fetch")
def sign(call: Call) -> None:
    """Every request goes out with the exchanged Copilot token and the host it named, which is the plan's."""
    provider = call.args[0]
    if provider.api != "copilot":
        return
    if not (github := config.env().get(TOKEN)):  # read anew: another session may have signed in
        raise RuntimeError(SIGN_IN)
    try:
        answer = exchange(github)
    except urllib.error.HTTPError:
        raise RuntimeError(SIGN_IN) from None
    if host := (answer.get("endpoints") or {}).get("api"):
        provider.url = host.rstrip("/")
    headers = dict(HEADERS)
    if call.args[1].startswith("/auto"):
        headers["X-GitHub-Api-Version"] = AUTO_VERSION
    if not call.args[1].startswith("/auto") and (session := provider._extras.get("copilot.session")):
        headers["Copilot-Session-Token"] = session
    provider.headers = {"Authorization": f"Bearer {answer['token']}", **headers}
    if provider._extras.get("copilot.omit_model") and len(call.args) > 2 and isinstance(call.args[2], dict):
        call.args[2].pop("model", None)  # Auto with no session to ask: Copilot picks when the model is left out


@before("extensions.llm.models")
async def models(call: Call) -> None:
    """Auto first, then the models by id: Copilot lists no `auto` in /models, and it is the only model a Student plan may pick.

    Beside `auto` itself (the default tier, balance) each tier is its own model: `auto/efficiency` and
    `auto/intelligence` ask POST /auto to bias its pick toward cheaper or more capable models.
    """
    provider = call.args[0]
    if provider.api == "copilot":
        with await asyncio.to_thread(llm.fetch, provider, "/models") as response:
            ids = sorted(model["id"] for model in json.load(response)["data"] if model.get("id"))
        call.result = ["auto", "auto/balance", "auto/efficiency", "auto/intelligence",
                       *[model for model in ids if model != "auto" and not model.startswith("auto/")]]


def prompt_of(messages: list[dict]) -> str:
    """The last thing the user said, as text: what POST /auto picks a model for."""
    for message in reversed(messages):
        if message["role"] != "user":
            continue
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            text = "".join(piece.get("text", "") for piece in content if piece.get("type") == "text")
            if text.strip():
                return text
    return "hi"


async def chat(provider: llm.Provider, model: str, messages: list[dict], on_text, tools) -> dict:
    """Chat completions, with Auto resolved: POST /auto picks the model and gives the session its requests carry.

    Without an Auto session to ask, or when the pick is not served on chat completions, the model is left
    out and Copilot picks on the request itself. A refusal after a piece arrived is raised, not retried.
    """
    if model != "auto" and not model.startswith("auto/"):
        return await llm.chat_completions(provider, model, messages, on_text, tools)
    tier = model.removeprefix("auto/") if model.startswith("auto/") else "balance"
    if tier not in TIERS:
        tier = "balance"
    github = f"{config.env().get(TOKEN, '')}:{tier}"
    session = auto_sessions.get(github)
    if not session or session["expires_at"] < time.time() + 60:
        try:
            with await asyncio.to_thread(llm.fetch, provider, "/auto", {"prompt": prompt_of(messages), "tier": tier}) as response:
                answer = json.load(response)
            picked = answer["selected_model"]
            session = {"token": answer["session_token"], "model": picked["id"],
                       "expires_at": answer.get("expires_at") or int(time.time()) + 3600,
                       "endpoints": picked.get("supported_endpoints") or []}
            auto_sessions[github] = session
        except asyncio.CancelledError:
            raise
        except Exception:
            session = None  # no Auto to ask: the request below goes without a model
    arrived = []
    def hear(text):
        arrived.append(text)
        on_text(text)
    if session and (not session["endpoints"] or "/chat/completions" in session["endpoints"]):
        provider._extras["copilot.session"] = session["token"]
        try:
            return await llm.chat_completions(provider, session["model"], messages, hear, tools)
        except RuntimeError:
            if arrived:
                raise
            auto_sessions.pop(github, None)  # the pick was refused: ask again next time
    provider._extras.pop("copilot.session", None)
    provider._extras["copilot.omit_model"] = True
    return await llm.chat_completions(provider, model, messages, on_text, tools)


llm.PRESETS["copilot"] = PRESET
llm.APIS["copilot"] = chat
