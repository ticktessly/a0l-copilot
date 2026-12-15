# a0l-copilot

A [Muse](https://github.com/features/copilot) subscription as a provider
for [A0 Lite](https://github.com/agent0ai/a0lite), as a plugin — the repository is
not modified.

## Install

```sh
a0lite plugins install ticktessly/a0l-copilot
```

Then run `/provider`, choose **GitHub Copilot**, and sign in with the device code the
dialog shows (open the address, enter the code). The GitHub token it issues is
kept in the `.env` of your global config root (`COPILOT_GITHUB_TOKEN`), like an
API key. Choosing `copilot` again later asks whether to stay signed in or sign
in again.

## How it works

Copilot's chat endpoint (`api.githubcopilot.com`, or the host your plan uses) is
OpenAI-compatible chat completions, but it does not take a GitHub token
directly. So, per process:

1. Sign in once through GitHub's OAuth device flow (VS Code's Copilot Chat
   client id — personal access tokens are never accepted by the exchange).
2. Exchange the GitHub token at `api.githubcopilot.com`'s companion endpoint
   `api.github.com/copilot_internal/v2/token` for a short-lived Copilot token,
   cached in memory until a minute before it expires.
3. Send requests with that token, the editor identity headers Copilot requires
   (`Copilot-Integration-Id: vscode-chat`, `Editor-Version`, …), and the base
   address the exchange names for your plan.

The provider itself is plain chat completions: models come from `GET /models`,
streaming, tools and usage behave as with any other provider. Set request
parameters with `/params` as usual.

One model needs explaining: **Auto**. Copilot's `/models` never lists it (on
Free and Student plans every listed model is picker-disabled — Auto is the only
model the plan may use), so the plugin adds it itself, first in the list.
Choosing `auto` asks `POST /auto` with your prompt for a session: Copilot picks
the model and mints the session token the request then carries, and the pick is
reused until it expires. `auto` asks at the default routing tier, `balance`;
`auto/efficiency` and `auto/intelligence` bias the pick toward cheaper or more
capable models. If Copilot offers no Auto session, the model is left out of the
request and Copilot picks on the request itself.

## Layout

```
pyproject.toml      the uv project (no build: a plugin is a folder, not a package)
plugin.json         the plugin's name and metadata, read by A0 Lite
extensions/
  copilot.py        the provider: sign-in, exchange, hooks
tests/              contract tests against a local stand-in server
```

The plugin has no dependencies — A0 Lite's Python and the standard library are
all `extensions/copilot.py` uses. `pyproject.toml` only describes the
development environment; A0 Lite downloads this folder as-is when installing.

## Develop

Work in the clone, then copy or link it into the global plugins folder and
reload:

```sh
ln -s ~/a0l-copilot ~/.a0lite/config/.a0lite/plugins/ticktessly/a0l_copilot
```

(replace the link with `a0lite plugins install ticktessly/a0l-copilot` for the
released version). Restart or `/reload` to load changes — plugins load once at
boot.

Tests serve a local stand-in for the exchange and the chat endpoint, importing
A0 Lite's own code from `A0LITE_SRC` (default `~/a0lite/a0lite`):

```sh
uv run python -m unittest discover tests
```
