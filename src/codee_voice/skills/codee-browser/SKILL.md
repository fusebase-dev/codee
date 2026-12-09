---
name: codee-browser
description: Look at the page in the user's Chrome tab and mark parts of it, when a message comes from the Codee voice panel. Screenshot, page data with network requests, console, CSS query, page outline, numbered highlight boxes with notes.
---

# codee-browser

Messages from the Codee voice panel name this script and a link id. Run it with
plain `python3` from any folder:

```
python3 <project>/.claude/skills/codee-browser/browser.py --link LINK COMMAND
```

The commands only read the page and draw boxes. They work on the active tab of
the panel's window, in the top frame only. You cannot click, type or open pages.
The user sees a grey line in the panel for each command; no confirmation.

## Commands

| Command | Use it to | Output |
|---------|-----------|--------|
| `screenshot` | see what the user sees | PNG path (open it to look at it), URL, title, viewport size |
| `info` | find failed or slow requests, the page address, the browser | URL, title, user agent, language, platform, viewport; newest 100 network requests and all failed ones since the page loaded |
| `console` | find JavaScript errors and warnings | newest 200 console entries and exceptions since the page loaded |
| `structure` | learn how the page is built and get selectors | outline of landmarks, headings, forms, fields, buttons, links, lists, tables and images with short selectors (max 30 KB) |
| `query SELECTOR` | read the elements of a CSS selector | count; first 20 matches with tag, selector, visible, box, text, attributes, HTML |
| `highlight --selector S --note TEXT` | point at elements | numbers of the new boxes (max 10 per call) |
| `highlight --rect X,Y,W,H --note TEXT` | point at an area (viewport pixels, from a screenshot) | numbers of the new boxes |
| `clear` | remove all boxes | number of boxes removed |

## How to work

- Start with `structure` or `screenshot`, then use `query` for the details.
- For "why does it not work" questions, look at `console` and `info` first.
- Highlight the parts you talk about and say their numbers in your answer
  ("box 2 is the Save button"). Keep notes short: they show on the page.
- When the topic changes, run `clear` before you draw new boxes.
- `info` lists only the requests since the panel connected to the tab (see
  "Network capture since"). If a request you need is missing, ask the user to
  reload the page, then run `info` again. `console` also has the messages from
  before the panel connected.
- A long output ends with "(N more not shown)". Use a narrower selector to see more.
- Password values are never read.

## Recordings

The panel can record the Chrome window with the user's voice: the video shows
every tab the user opens during the recording. Then the message has no
typed request; it looks like this:

```
The user sent a recording of their Chrome window with their voice. Their request is in what they say.
Video: /abs/path/recording.webm (1:23, 18.4 MB)
Events: /abs/path/events.json
Speech language: en. Transcribe with this language set (language parameter), do not detect it.
```

The `Speech language` line is there only when the user set a language. The
files stay on this host for 1 day.

1. Transcribe the audio first: the request is in it. The video can be above
   the 25 MB limit of transcription APIs, so extract the audio:
   `ffmpeg -i recording.webm -vn -ac 1 -ar 16000 -c:a libopus -b:a 24k speech.ogg`.
   With a `Speech language` line, set that language in the transcription
   request (for OpenAI: the `language` parameter); otherwise let it detect.
2. Read events.json. `duration_ms` is the length, `page` has the URL, title
   and browser at Stop, `tabs` lists the tabs that were on the screen ({url,
   title}, first one = the start tab), `stop_reason` is `user`, `limit` or
   `capture_ended` (the user stopped sharing the window in Chrome; an older
   panel can send `tab_closed`).
   Each event has `t` (ms from the start) and `type`:

   | type | Fields |
   |------|--------|
   | `start` | url, viewport {w, h}, dpr, scroll {x, y} |
   | `pointer` | x, y |
   | `click`, `hover` | x, y, selector, text |
   | `selection` | text, selector, context |
   | `arrow` | from {x, y}, to {x, y}, target {selector, text} |
   | `rect` | x, y, w, h, elements [{selector, text}] |
   | `clear` | shapes |
   | `scroll` | x, y |
   | `resize` | w, h |
   | `key` | key (`Enter` or `Escape` only) |
   | `visibility` | state (`hidden` or `visible`) |
   | `navigate` | url, kind (`load` or `url`) |
   | `tab` | url, title (the user switched to this tab) |
   | `console` | level, text, url, line |
   | `request` | method, url, status, ms, error |
   | `stop` | reason |

   Coordinates are viewport CSS pixels of the page. Typed text and field values are never recorded. Events come from
   the top frame of the tab on the screen only: after a `tab` event they are
   from that tab (a new `start` event gives its viewport). The video is the
   whole window, so its frame also has the Chrome tab strip and address bar
   above the viewport.
3. Match what the user says with the events near the same time ("this
   button" = the click, hover, arrow or rect at that moment). Take a frame
   where you need to see the page:
   `ffmpeg -ss <seconds> -i recording.webm -frames:v 1 frame.png`.
   The dark toolbar at the bottom left, the pointer dot and the red arrows
   and rectangles are the recording tools, not the page.
4. The tab can have changed since the recording: use the commands above to
   look at the page as it is now.

## Errors (exit code 1)

- "The Codee panel is not open in Chrome. Ask the user to open it." Say this to
  the user; do not try again in a loop.
- "The browser did not answer in 30 seconds." The tab can be busy or closed. Try
  once more, then tell the user.
- Any other sentence comes from the browser (for example, Chrome does not let
  extensions read `chrome://` pages). Tell the user in plain words.
