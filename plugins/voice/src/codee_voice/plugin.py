"""Talk to Codee by voice from a Chrome side panel about the open page.

The extension (``browser-extensions/codee``) sends what the user said to the
routes in ``api.py``; they run a normal agent turn through Codee's agent
queue, the same one the MCP plugin uses.
"""
from pathlib import Path

from codee_plugin_abstract.plugin import AbstractCodeePlugin, PluginField

from codee_voice.store import Store

DEFAULT_AGENT = "default"
AGENTS = ((DEFAULT_AGENT, "Codee default"), ("claude_code", "Claude Code"),
          ("github_copilot", "GitHub Copilot"), ("codex", "Codex"),
          ("opencode", "OpenCode"))


class VoicePlugin(AbstractCodeePlugin):
    NAME = "voice"
    DISPLAY_NAME = "Voice"
    # Being on lets a signed-in browser run agents on this host.
    ENABLED_BY_DEFAULT = False
    SETTINGS_FIELDS = [
        PluginField("openai_api_key", "OpenAI API key", secret=True,
                    hint="Turns speech into text and answers into speech. "
                         "It stays on this Codee; the extension never gets it."),
        PluginField("stt_model", "Speech to text model",
                    default="gpt-4o-transcribe", placeholder="gpt-4o-transcribe"),
        PluginField("tts_model", "Text to speech model",
                    default="gpt-4o-mini-tts", placeholder="gpt-4o-mini-tts"),
        PluginField("agent", "Agent", choices=AGENTS, default=DEFAULT_AGENT,
                    hint="Agent for new voice conversations."),
        PluginField("model", "Model", placeholder="Agent default",
                    hint="A faster model answers faster."),
    ]
    DESCRIPTION = """\
Talk to Codee in a Chrome side panel about the page you have open. Codee can
take a screenshot, read the console and network requests, read the page and
mark parts of it.

1. [Download extension]({ADMIN_URL}/p/voice/codee-extension.zip) (it already
   has the address of this Codee) and unzip it.
2. Open `chrome://extensions` and turn on Developer mode.
3. Click Load unpacked and pick the unzipped folder.
4. Pin the Codee icon and click it on any page.

While the panel is open, Chrome shows "Codee started debugging this browser".
This is how Codee reads console and network data. Close the panel to stop it.
"""

    def store(self) -> Store:
        return Store(self.data_dir / "browser.db")

    def skills_dir(self) -> Path:
        return Path(__file__).parent / "skills"

    def http_routes(self, host):
        # Imported here: the executor loads the plugins too and serves nothing.
        from codee_voice.api import routes
        return routes(self.store(), host)
