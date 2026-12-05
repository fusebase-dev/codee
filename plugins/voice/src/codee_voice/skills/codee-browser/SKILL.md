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

## Errors (exit code 1)

- "The Codee panel is not open in Chrome. Ask the user to open it." Say this to
  the user; do not try again in a loop.
- "The browser did not answer in 30 seconds." The tab can be busy or closed. Try
  once more, then tell the user.
- Any other sentence comes from the browser (for example, Chrome does not let
  extensions read `chrome://` pages). Tell the user in plain words.
