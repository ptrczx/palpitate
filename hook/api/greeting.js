// Claudia's phone line asks this before she speaks: "who is calling?" It answers with her
// opening line. ElevenLabs sends {caller_id, called_number, agent_id, ...} and reads
// dynamic_variables.greeting from the answer (the agent's first message is "{{greeting}}").
//
// Settings (Vercel environment variables): HOOK_SECRET, OWNER_NUMBER, OWNER_NAME, STOCK_GREETING.
// Whatever goes wrong after the secret check, it still answers with the stock greeting,
// because a failed answer can stop the call from connecting.
const crypto = require("crypto");

const digits = (n) => String(n || "").replace(/\D/g, "").slice(-10);

function same(a, b) {
  const x = Buffer.from(String(a || "")), y = Buffer.from(String(b || ""));
  return x.length === y.length && crypto.timingSafeEqual(x, y);
}

module.exports = (req, res) => {
  if (!process.env.HOOK_SECRET || !same(req.headers["x-hook-secret"], process.env.HOOK_SECRET)) {
    return res.status(401).json({ error: "not allowed" });
  }
  const stock = process.env.STOCK_GREETING || "Hi, this is Claudia, an AI assistant. Who's calling?";
  let greeting = stock, kind = "screening";  // kind tells her which rules apply (see SCRIPT in calls.py)
  try {
    const body = typeof req.body === "string" ? JSON.parse(req.body) : req.body || {};
    const owner = digits(process.env.OWNER_NUMBER);
    if (owner.length === 10 && digits(body.caller_id) === owner) {
      const name = process.env.OWNER_NAME || "you";
      const lines = [`Hey ${name}, it's Claudia. What's up?`, `Hi ${name}! What do you need?`, `Hey ${name}. I'm here, go ahead.`];
      greeting = lines[Math.floor(Math.random() * lines.length)];
      kind = "owner";
    }
  } catch (e) {
    greeting = stock;
    kind = "screening";
  }
  res.status(200).json({ type: "conversation_initiation_client_data", dynamic_variables: { greeting, call_kind: kind, reminder: "none", errand: "none", callee: "none" } });  // reminder is only set on calls she places herself
};
