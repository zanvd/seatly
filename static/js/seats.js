// Keeps each seats-left count on the page current, by fetching the fragment its data-seats-url names every few
// seconds and putting it in place of the count.
//
// The server renders the count on load, so the page is complete without this script. It polls only while the tab is
// visible, and at once when the tab comes back or the page is restored, so a count never waits out an interval. The
// rest of the booking panel (its Reserve and waitlist actions, the started message) depends on whether seats are left
// and on whether the event is still open, so the page reloads when the count goes to or from zero, or the fragment
// comes back empty (the event has started or been cancelled). A failed or slow request keeps the old count and tries
// again on the next tick.
const POLL_MS = 5000;

const textOf = (html) => html.replace(/<[^>]*>/g, '').trim();
const isZero = (html) => /^\D*0 of /.test(textOf(html));

for (const box of document.querySelectorAll('[data-seats-url]')) {
    let busy = false;
    let stopped = false;
    let wasZero = isZero(box.innerHTML);

    const poll = async () => {
        if (busy || stopped || document.hidden) {
            return;
        }
        busy = true;
        try {
            // A timeout, so a request that never settles can't leave busy set and end the polling.
            const response = await fetch(box.dataset.seatsUrl, { signal: AbortSignal.timeout(POLL_MS) });
            if (response.status === 404) {
                stopped = true;
            } else if (response.ok) {
                const html = (await response.text()).trim();
                if (!html || isZero(html) !== wasZero) {
                    stopped = true;
                    location.reload();
                } else if (textOf(html) !== textOf(box.innerHTML)) {
                    // Only a change is written: a screen reader announces each write to the live region.
                    box.innerHTML = html;
                }
            }
        } catch {
            // Offline or timed out, say: keep the count and try again.
        } finally {
            busy = false;
        }
    };

    setInterval(poll, POLL_MS);
    document.addEventListener('visibilitychange', poll);
    window.addEventListener('pageshow', poll);
}
