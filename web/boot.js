// The opening screen (see boot.css). On the page: star fades in, the name slides out, the
// star spins the way it does while Claudia thinks, and once the first state has arrived the
// opening plays backwards and the star fades into the player. On the board's loading screen
// (deploy/loading.html, data-mode="wait") it spins until the server answers, then moves on.
(function () {
  const boot = document.getElementById("boot");
  if (!boot) return;
  const star = document.getElementById("boot-star");
  const word = document.getElementById("boot-word");
  const SPIN_MS = 3200, HALF_MS = SPIN_MS / 2, EASE = "cubic-bezier(0.6, 0, 0.4, 1)";  // as markspin in style.css
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  let spin = null, angle = 0;

  // The name's width in the screen-relative unit of boot.css, so it stays right if the
  // window changes size after this (the kiosk window does while it opens).
  function fullWidth() {
    const u = Math.min(innerHeight / 100, innerWidth * 0.005625);
    return "calc(" + (word.firstElementChild.offsetWidth / u).toFixed(3) + " * var(--u))";
  }

  async function open(instant) {
    // Both pictures must be in before anything shows; the name's width is measured below.
    const name = word.firstElementChild;
    await Promise.race([Promise.all([star, name].map((i) => i.decode().catch(() => {}))), wait(2500)]);
    if (instant) boot.classList.add("instant");
    star.classList.add("on");
    if (!instant) await wait(1100);
    word.style.width = fullWidth();
    word.classList.add("open");
    if (!instant) await wait(1300);
    void word.offsetWidth;   // apply the jump before transitions come back
    boot.classList.remove("instant");
  }

  function startSpin() {
    spin = star.animate([
      { transform: "rotate(0deg)", easing: EASE },
      { transform: "rotate(180deg)", easing: EASE },
      { transform: "rotate(360deg)" },
    ], { duration: SPIN_MS, iterations: Infinity });
  }

  // Resolves with the star standing still, after at least one half turn (or whole turns only).
  async function rest(whole) {
    const step = whole ? SPIN_MS : HALF_MS;
    const t = Number(spin.currentTime) || 0;
    const n = Math.max(1, Math.ceil(t / step - 0.03));
    await wait(Math.max(0, n * step - t));
    angle = whole ? 0 : (n % 2) * 180;
    spin.cancel();
    star.style.transform = "rotate(" + angle + "deg)";
  }

  async function leave() {
    word.style.width = "0px";
    word.classList.remove("open");
    await wait(1150);
    boot.classList.add("leaving");
    star.style.transform = "rotate(" + angle + "deg) scale(1.7)";
    await wait(850);
    boot.remove();
  }

  async function page() {
    const body = document.body;
    const ready = new Promise((done) => {
      const check = () => { if (body.dataset.view !== "boot") done(); };
      new MutationObserver(check).observe(body, { attributes: true, attributeFilter: ["data-view"] });
      check();
    });
    const carried = location.hash === "#booted";   // the loading screen already played the opening
    if (carried) history.replaceState(null, "", location.pathname);
    await open(carried);
    startSpin();
    await Promise.race([ready, wait(20000)]);
    await wait(400);   // let the first screen draw underneath
    await rest(false);
    await leave();
  }

  async function waitForServer() {
    const url = boot.dataset.url;
    const up = (async () => {
      for (;;) {
        try { await fetch(url, { mode: "no-cors", cache: "no-store" }); return; }
        catch (e) { await wait(500); }
      }
    })();
    await open(location.hash === "#carried");   // the boot stage already played the opening
    startSpin();
    await up;
    await rest(true);
    location.replace(url + "#booted");
  }

  (boot.dataset.mode === "wait" ? waitForServer : page)();
})();
