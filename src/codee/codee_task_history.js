/* The parts of the page Task history that only the browser can do. */

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const twoDigits = (number) => String(number).padStart(2, "0");

/** "10 Dec 09:41" in the time zone of the browser, with the year if it is not this year. */
export function localTime(iso) {
  const at = new Date(iso);
  const year = at.getFullYear() === new Date().getFullYear() ? "" : ` ${at.getFullYear()}`;
  return `${at.getDate()} ${MONTHS[at.getMonth()]}${year} ${twoDigits(at.getHours())}:${twoDigits(at.getMinutes())}`;
}

/** The names of the columns are outside the part that scrolls to the side, so that they stay at the top. */
export function moveColumnNames(event) {
  event.currentTarget.previousElementSibling.scrollLeft = event.currentTarget.scrollLeft;
}

/** Close the details as a second click on their step or line does, and go back to it. */
export function closeDetails(event) {
  const opener = event.currentTarget.closest(".th-card").querySelector('button[aria-expanded="true"]');
  opener.focus();
  opener.click();
}

export function goToCurrentStep() {
  const step = document.getElementById("th-current");
  step.scrollIntoView({ block: "center", inline: "center" });
  step.focus({ preventScroll: true });
}

const PAGES = { "": "Dashboard", "/runs": "Runs", "/workflow": "Workflow" };

/** The address and the name of the page from which the user came, null for a new tab and in old browsers. */
function previousPage() {
  const { navigation } = window;
  const address = navigation?.entries()[navigation.currentEntry.index - 1]?.url;
  if (!address) return null;
  const { pathname, search, searchParams } = new URL(address);
  const path = pathname.replace(/\/$/, "");
  const name = path === "/task-history" ? searchParams.get("key") : PAGES[path];
  return name ? { href: pathname + search, name } : null;
}

export function pageBefore() {
  return previousPage() ?? { href: "/", name: "Dashboard" };
}

/** Go back as the browser does. A new entry would make a circle between a story and its subtask. */
export function goBack(event) {
  const opensNewTab = event.ctrlKey || event.metaKey || event.shiftKey || event.altKey;
  if (opensNewTab || !previousPage()) return;
  event.preventDefault();
  window.history.back();
}
