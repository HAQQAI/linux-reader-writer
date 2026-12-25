const HOST_NAME = "com.linux_reader_writer.smart_read";

async function sendActiveTab(tab) {
  if (!tab || !tab.id) return;
  try {
    const [{ result }] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: () => {
        const sel = (window.getSelection() || "").toString().trim();
        const clone = document.documentElement.cloneNode(true);
        // Strip heavy/noise elements in-page before sending
        const selectors = [
          "script", "style", "noscript", "svg", "canvas", "iframe",
          "nav", "aside", "footer", "header",
          "[role='navigation']", "[role='banner']", "[role='contentinfo']",
          "[role='complementary']", "[role='dialog']", "[aria-hidden='true']",
          ".sidebar", ".side-bar", ".cookie-banner", ".cookie-consent",
          ".ads", ".advertisement", ".related-articles", ".newsletter",
          "#sidebar", "#cookie-banner", "#comments"
        ];
        for (const q of selectors) {
          clone.querySelectorAll(q).forEach((el) => el.remove());
        }
        return {
          url: location.href,
          title: document.title,
          anchor: sel,
          html: clone.outerHTML.slice(0, 500000),
          text: (document.body ? document.body.innerText : "").slice(0, 300000),
          ts: Date.now()
        };
      }
    });
    if (result) {
      chrome.runtime.sendNativeMessage(HOST_NAME, { action: "save_and_read", payload: result }, () => {
        void chrome.runtime.lastError;
      });
    }
  } catch (_err) {
    // Restricted page (chrome://, etc.)
  }
}

chrome.action.onClicked.addListener(sendActiveTab);
chrome.commands.onCommand.addListener(async (cmd) => {
  if (cmd !== "smart-read-send") return;
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  await sendActiveTab(tab);
});
