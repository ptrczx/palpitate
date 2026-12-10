// Phone Claudia's "ask_desk" tool lands here. The request waits in the store until the desk
// player collects it (api/desk.js), does it, and puts the answer back; that answer is this
// call's reply. Only calls from the owner's own number get through.
const crypto = require("crypto");
const { redis, allowed, digits, body } = require("./_store");

const WAIT_MS = 40000;
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

module.exports = async (req, res) => {
  if (!allowed(req)) return res.status(401).json({ error: "not allowed" });
  try {
    const b = body(req);
    const owner = digits(process.env.OWNER_NUMBER);
    // The owner called her (caller), or she called the owner with a reminder (called).
    if (owner.length !== 10 || (digits(b.caller) !== owner && digits(b.called) !== owner)) {
      return res.status(200).json({ reply: "Refused: this only works on a call from the owner's own phone." });
    }
    const text = String(b.request || "").trim().slice(0, 1500);
    if (!text) return res.status(200).json({ reply: "Nothing was asked." });
    const id = crypto.randomBytes(9).toString("hex");
    await redis("RPUSH", "jobs", JSON.stringify({ id, text, at: Date.now() }));
    await redis("EXPIRE", "jobs", 90);
    const end = Date.now() + WAIT_MS;
    while (Date.now() < end) {
      const reply = await redis("LPOP", "reply:" + id);
      if (reply !== null) return res.status(200).json({ reply });
      await sleep(500);
    }
    return res.status(200).json({ reply: "The desk did not answer in time. The Mac may be asleep or off, or the request is still running there." });
  } catch (e) {
    return res.status(200).json({ reply: "The link to the desk is not working right now." });
  }
};
