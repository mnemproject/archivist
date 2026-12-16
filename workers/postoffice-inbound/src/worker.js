/**
 * postoffice-inbound — Cloudflare Email Worker
 *
 * A thin forwarder. Cloudflare Email Routing hands us each inbound message;
 * we POST the raw message + envelope + auth verdicts to the mnem postoffice
 * endpoint. ALL parsing happens server-side (rebuild-don't-trust) — this
 * worker extracts nothing from the body.
 */

const MAX_RAW_BYTES = 10 * 1024 * 1024; // 10 MiB

export default {
  async email(message, env, ctx) {
    if (message.rawSize > MAX_RAW_BYTES) {
      // REJECT (not an error) — the sender gets a bounce. We never
      // truncate MIME to fit; oversize mail is refused outright.
      message.setReject("message too large");
      return;
    }

    const rawBytes = await readAll(message.raw);
    const rawMime = base64Encode(rawBytes);

    const authResults = message.headers.get("authentication-results");
    const verdicts = extractVerdicts(authResults);

    const packet = {
      envelope_to: message.to,
      envelope_from: message.from,
      verdicts,
      raw_mime: rawMime,
      received_at: new Date().toISOString(),
    };

    const url = `${env.POSTOFFICE_URL}/inbound/${env.DEPLOYMENT}`;

    let response;
    try {
      response = await fetch(url, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${env.POSTOFFICE_CAPABILITY}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify(packet),
      });
    } catch (err) {
      // Fetch threw (network failure, etc). Throw so Cloudflare retries
      // delivery later.
      throw new Error(`postoffice inbound POST failed: ${err}`);
    }

    if (!response.ok) {
      // Non-2xx from the server. Throw so Cloudflare retries delivery
      // later (5xx semantics) rather than silently dropping the message.
      throw new Error(
        `postoffice inbound POST returned ${response.status}: ${await safeText(response)}`
      );
    }

    // 2xx — accepted. Return normally.
  },
};

/** Buffer a ReadableStream fully into a Uint8Array. */
async function readAll(stream) {
  const reader = stream.getReader();
  const chunks = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    total += value.length;
  }
  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.length;
  }
  return out;
}

/** Base64-encode a Uint8Array without blowing the call stack on large inputs. */
function base64Encode(bytes) {
  const CHUNK_SIZE = 0x8000; // 32 KiB — safe for String.fromCharCode.apply
  let binary = "";
  for (let i = 0; i < bytes.length; i += CHUNK_SIZE) {
    const chunk = bytes.subarray(i, i + CHUNK_SIZE);
    binary += String.fromCharCode.apply(null, chunk);
  }
  return btoa(binary);
}

/**
 * Extract spf/dkim/dmarc verdicts from an Authentication-Results header.
 *
 * NOT TRUSTED FOR DELIVERY (plan D2): `headers.get` joins every Authentication-Results field, including any
 * the sender wrote, and this takes the first matching token, so a sender can forge `dmarc=pass`. The postoffice
 * re-derives the sender's authentication SERVER-SIDE from the raw message (services/postoffice/postoffice/
 * authres.py: the provider's FIRST A-R field, RFC 8601-parsed, authserv-id checked). These verdicts now only
 * feed the `quarantined` triage flag on a delivered email leaf.
 */
function extractVerdicts(authResults) {
  return {
    spf: extractToken(authResults, "spf"),
    dkim: extractToken(authResults, "dkim"),
    dmarc: extractToken(authResults, "dmarc"),
  };
}

function extractToken(headerValue, mechanism) {
  if (!headerValue) return null;
  const match = new RegExp(`\\b${mechanism}\\s*=\\s*([a-zA-Z0-9_-]+)`, "i").exec(
    headerValue
  );
  return match ? match[1].toLowerCase() : null;
}

async function safeText(response) {
  try {
    return await response.text();
  } catch {
    return "<unreadable body>";
  }
}
