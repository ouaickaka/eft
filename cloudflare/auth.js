let accessKeys = { keys: [], expires: 0 };

function b64urlBytes(value) {
  const padded = value.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (value.length % 4)) % 4);
  const raw = atob(padded);
  const out = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}

async function accessKey(kid, team) {
  if (Date.now() > accessKeys.expires) {
    const response = await fetch("https://" + team + "/cdn-cgi/access/certs");
    if (!response.ok) return null;
    const data = await response.json();
    accessKeys = { keys: data.keys || [], expires: Date.now() + 60 * 60 * 1000 };
  }
  return accessKeys.keys.find((key) => key.kid === kid) || null;
}

export async function verifyAccess(request, env) {
  const token = request.headers.get("Cf-Access-Jwt-Assertion");
  if (!token) return false;
  const parts = token.split(".");
  if (parts.length !== 3) return false;
  const [headerPart, payloadPart, signaturePart] = parts;
  let header, payload;
  try {
    header = JSON.parse(new TextDecoder().decode(b64urlBytes(headerPart)));
    payload = JSON.parse(new TextDecoder().decode(b64urlBytes(payloadPart)));
  } catch {
    return false;
  }
  if (header.alg !== "RS256") return false;
  const now = Math.floor(Date.now() / 1000);
  if (!payload.exp || payload.exp <= now || (payload.nbf && payload.nbf > now + 60)) return false;
  const expectedAud = env.ACCESS_AUD;
  const team = env.ACCESS_TEAM_DOMAIN;
  if (!expectedAud || !team) return false;
  const audience = payload.aud;
  const audOk = Array.isArray(audience) ? audience.includes(expectedAud) : audience === expectedAud;
  if (!audOk) return false;
  const key = await accessKey(header.kid, team);
  if (!key) return false;
  try {
    const cryptoKey = await crypto.subtle.importKey(
      "jwk", key, { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["verify"],
    );
    return await crypto.subtle.verify(
      "RSASSA-PKCS1-v1_5", cryptoKey, b64urlBytes(signaturePart),
      new TextEncoder().encode(headerPart + "." + payloadPart),
    );
  } catch {
    return false;
  }
}
