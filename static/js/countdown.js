// Counts each hold's countdown on the page down to 0:00, as M:SS, then reloads the page to show the hold has expired.
//
// The server renders the seconds left, rounded up, in data-seconds-left. Counting goes by the time passed since the
// script ran, not by the hold's expiry time, so a device clock that's off doesn't matter. The page loaded after the
// server counted, so 0:00 comes at or after the expiry, and the reloaded page shows the hold as expired.
//
// That needs a freshly rendered page: one the browser kept would start again from its old count. So each page that
// loads this script tells the browser not to store it while a hold is running (see the render_to_response() of
// EventDetailView and MyReservationsView).
for (const timer of document.querySelectorAll('[data-seconds-left]')) {
    const end = Date.now() + Number(timer.dataset.secondsLeft) * 1000;
    // More often than once a second, so a late tick shows the right second anyway, and the page reloads close to 0:00.
    const interval = setInterval(() => {
        const left = Math.max(0, Math.ceil((end - Date.now()) / 1000));
        timer.textContent = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`;
        if (left === 0) {
            clearInterval(interval);
            location.reload();
        }
    }, 250);
}
