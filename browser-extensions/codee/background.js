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
