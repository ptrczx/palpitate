// The desk player's side of the relay. GET takes the next waiting request (or none);
// POST {id, reply} hands back the answer. The Mac only ever calls out to this.
const { redis, allowed, body } = require("./_store");

module.exports = async (req, res) => {
  if (!allowed(req)) return res.status(401).json({ error: "not allowed" });
  try {
    if (req.method === "POST") {
      const b = body(req);
      if (!/^[0-9a-f]{18}$/.test(String(b.id || ""))) return res.status(400).json({ error: "bad id" });
      await redis("RPUSH", "reply:" + b.id, String(b.reply || "").slice(0, 4000));
      await redis("EXPIRE", "reply:" + b.id, 90);
      return res.status(200).json({ ok: true });
    }
    for (;;) {
      const raw = await redis("LPOP", "jobs");
      if (raw === null) return res.status(200).json({ job: null });
      const job = JSON.parse(raw);
      if (Date.now() - job.at < 38000) return res.status(200).json({ job: { id: job.id, text: job.text } });
    }  // older ones: the phone has stopped waiting for them
  } catch (e) {
    return res.status(503).json({ error: "store unavailable" });
  }
};
