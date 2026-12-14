// POST /api/leads -> append to Google Sheet
// Requires GOOGLE_SERVICE_ACCOUNT_JSON and LEADS_SHEET_ID env vars in Pages

export async function onRequestPost(context) {
  try {
    const body = await context.request.json();
    const { email, institution, notes } = body;

    if (!email || !institution) {
      return new Response(JSON.stringify({ error: "email and institution required" }), {
        status: 422,
        headers: { "Content-Type": "application/json" }
      });
    }

    // Get service account from env
    const saJson = context.env.GOOGLE_SERVICE_ACCOUNT_JSON;
    const sheetId = context.env.LEADS_SHEET_ID;

    if (!saJson || !sheetId) {
      console.error("Missing GOOGLE_SERVICE_ACCOUNT_JSON or LEADS_SHEET_ID");
      return new Response(JSON.stringify({ error: "server config error" }), {
        status: 500,
        headers: { "Content-Type": "application/json" }
      });
    }

    const sa = JSON.parse(saJson);

    // Get access token from service account
    const token = await getAccessToken(sa);

    // Append row to sheet
    const timestamp = new Date().toISOString();
    const values = [[timestamp, email, institution, notes || ""]];

    const appendUrl = `https://sheets.googleapis.com/v4/spreadsheets/${sheetId}/values/A:D:append?valueInputOption=USER_ENTERED`;
    
    const res = await fetch(appendUrl, {
      method: "POST",
      headers: {
        "Authorization": `Bearer ${token}`,
        "Content-Type": "application/json"
      },
      body: JSON.stringify({ values })
    });

    if (!res.ok) {
      const err = await res.text();
      console.error("Sheets API error:", err);
      return new Response(JSON.stringify({ error: "failed to save" }), {
        status: 500,
        headers: { "Content-Type": "application/json" }
      });
    }

    return new Response(JSON.stringify({ ok: true }), {
      headers: { "Content-Type": "application/json" }
    });

  } catch (e) {
    console.error("leads error:", e);
    return new Response(JSON.stringify({ error: e.message }), {
      status: 500,
      headers: { "Content-Type": "application/json" }
    });
  }
}

// Generate JWT and exchange for access token
async function getAccessToken(sa) {
  const now = Math.floor(Date.now() / 1000);
  const header = { alg: "RS256", typ: "JWT" };
  const payload = {
    iss: sa.client_email,
    scope: "https://www.googleapis.com/auth/spreadsheets",
    aud: "https://oauth2.googleapis.com/token",
    iat: now,
    exp: now + 3600
  };

  const jwt = await signJwt(header, payload, sa.private_key);

  const tokenRes = await fetch("https://oauth2.googleapis.com/token", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: `grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer&assertion=${jwt}`
  });

  const tokenData = await tokenRes.json();
  return tokenData.access_token;
}

// Sign JWT with RS256
async function signJwt(header, payload, privateKeyPem) {
  const enc = new TextEncoder();
  
  const b64Header = btoa(JSON.stringify(header)).replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");
  const b64Payload = btoa(JSON.stringify(payload)).replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");
  const signingInput = `${b64Header}.${b64Payload}`;

  // Import private key
  const pemContents = privateKeyPem
    .replace("-----BEGIN PRIVATE KEY-----", "")
    .replace("-----END PRIVATE KEY-----", "")
    .replace(/\s/g, "");
  
  const binaryKey = Uint8Array.from(atob(pemContents), c => c.charCodeAt(0));
  
  const key = await crypto.subtle.importKey(
    "pkcs8",
    binaryKey,
    { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
    false,
    ["sign"]
  );

  const signature = await crypto.subtle.sign(
    "RSASSA-PKCS1-v1_5",
    key,
    enc.encode(signingInput)
  );

  const b64Sig = btoa(String.fromCharCode(...new Uint8Array(signature)))
    .replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");

  return `${signingInput}.${b64Sig}`;
}
