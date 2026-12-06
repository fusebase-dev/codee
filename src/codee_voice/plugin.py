"""Talk to Codee by voice from a Chrome side panel about the open page.

The extension (``browser-extensions/codee``) sends what the user said to the
routes in ``api.py``; they run a normal agent turn through Codee's agent
queue, the same one the MCP plugin uses.
"""
import io
import json
import zipfile
from pathlib import Path

from starlette.responses import Response

from codee_plugin_abstract.plugin import AbstractCodeePlugin, PluginField

from codee_voice.store import Store

ZIP_NAME = "codee-extension.zip"
# ponytail: found in the repo checkout (editable install). A released wheel
# needs the extension files copied in at build time; add that when the plugin
# is published.
EXTENSION_DIR = Path(__file__).parents[2] / "browser-extensions" / "codee"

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
        PluginField("voice_prompt", "Voice prompt", multiline=True,
                    hint="Added to every voice message, after the built-in "
                         "voice instructions."),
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
        # serve_http gets no admin URL; Codee calls this first, on the same
        # plugin object.
        self.base_url = host.base_url
        # Imported here: the executor loads the plugins too and serves nothing.
        from codee_voice.api import routes
        return routes(self.store(), host)

    def serve_http(self, request, path, settings):
        if path != ZIP_NAME or not EXTENSION_DIR.is_dir():
            return None
        return Response(extension_zip(self.base_url()),
                        media_type="application/zip",
                        headers={"Content-Disposition":
                                 f'attachment; filename="{ZIP_NAME}"'})


def extension_zip(codee_url: str) -> bytes:
    """The extension folder as ``codee/...``, with this Codee's address."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for file in sorted(EXTENSION_DIR.rglob("*")):
            name = file.relative_to(EXTENSION_DIR).as_posix()
            if file.is_file() and name != "config.json":
                archive.write(file, f"codee/{name}")
        archive.writestr("codee/config.json",
                         json.dumps({"codeeUrl": codee_url}, indent=2) + "\n")
    return buffer.getvalue()
