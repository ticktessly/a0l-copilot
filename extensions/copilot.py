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
    provider.headers = {"Authorization": f"Bearer {answer['token']}", **HEADERS}


llm.PRESETS["copilot"] = PRESET
llm.APIS["copilot"] = llm.chat_completions
