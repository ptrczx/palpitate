// The relay's small store (Upstash Redis over its REST interface), and the shared checks.
const crypto = require("crypto");

const URL_ = process.env.KV_REST_API_URL || process.env.UPSTASH_REDIS_REST_URL;
const TOKEN = process.env.KV_REST_API_TOKEN || process.env.UPSTASH_REDIS_REST_TOKEN;

async function redis(...command) {
  if (!URL_ || !TOKEN) throw new Error("no store");
  const r = await fetch(URL_, { method: "POST", headers: { Authorization: "Bearer " + TOKEN }, body: JSON.stringify(command) });
  const out = await r.json();
  if (out.error) throw new Error(out.error);
  return out.result;
}

function allowed(req) {
  const a = Buffer.from(String(req.headers["x-hook-secret"] || "")), b = Buffer.from(String(process.env.HOOK_SECRET || ""));
  return b.length > 0 && a.length === b.length && crypto.timingSafeEqual(a, b);
}

const digits = (n) => String(n || "").replace(/\D/g, "").slice(-10);
const body = (req) => (typeof req.body === "string" ? JSON.parse(req.body || "{}") : req.body || {});

module.exports = { redis, allowed, digits, body };
