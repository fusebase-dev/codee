// A click on the toolbar icon opens the side panel.
chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true })
  .catch((error) => console.error(error));

// The panel attaches the debugger to its target tab and sends the tab id on the
// "debugger" port. When the panel closes, the port disconnects: detach, so the
// Chrome bar goes away.
chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "debugger") return;
  let tabId = null;
  port.onMessage.addListener((message) => {
    tabId = message.tabId ?? null;
  });
  port.onDisconnect.addListener(() => {
    if (tabId !== null) chrome.debugger.detach({ tabId }).catch(() => {});
  });
});

// The record shortcut. Chrome lets the extension capture a tab only after an icon click
// or a shortcut press on it, and a side panel opens only inside that press: so open the
// panel first, before any await. Then the panel starts or stops the recording of this
// tab; a panel that is not open yet reads the command from the session storage.
chrome.commands.onCommand.addListener((name, tab) => {
  if (name !== "record" || !tab) return;
  chrome.sidePanel.open({ windowId: tab.windowId }).catch((error) => console.error(error));
  const recordCommand = { tabId: tab.id, at: Date.now() };
  chrome.storage.session.set({ recordCommand });
  chrome.runtime.sendMessage({ recordCommand }).catch(() => {}); // no panel open yet
});
