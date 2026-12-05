"use strict";
// A side panel cannot show the Chrome microphone prompt, so this tab asks for it.
// The permission is for the whole extension: the panel can then record.

const $ = (id) => document.getElementById(id);

async function ask() {
  $("again").hidden = true;
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    stream.getTracks().forEach((track) => track.stop());
  } catch (error) {
    $("title").textContent = "Chrome did not allow the microphone";
    $("text").textContent = error.name === "NotAllowedError"
      ? "Click the icon at the right end of the address bar, allow the microphone, then click Try again."
      : "Chrome found no microphone. Connect one, then click Try again.";
    $("again").hidden = false;
    return;
  }
  $("title").textContent = "Done. You can close this tab";
  $("text").textContent = "Go back to the Codee side panel and talk.";
  chrome.runtime.sendMessage({ micAllowed: true }).catch(() => {}); // no panel open
  setTimeout(closeTab, 1200);
}

// Go back to the page the user talks about, then close this tab.
async function closeTab() {
  const back = Number(new URLSearchParams(location.search).get("back"));
  if (back) await chrome.tabs.update(back, { active: true }).catch(() => {}); // the tab was closed
  chrome.tabs.remove((await chrome.tabs.getCurrent()).id);
}

$("again").addEventListener("click", ask);
ask();
