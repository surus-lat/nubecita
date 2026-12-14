// POST /api/leads -> append to Google Sheet

export async function onRequestPost(context) {
  // CORS headers
  const corsHeaders = {
    "Access-Control-Allow-Origin": "*",
    "Content-Type": "application/json"
  };

  try {
    const body = await context.request.json();
    const { email, institution, notes } = body;

    if (!email || !institution) {
      return new Response(JSON.stringify({ error: "email and institution required" }), {
        status: 422, headers: corsHeaders
      });
    }

    // Get env vars - Pages uses context.env
    const saJson = context.env.GOOGLE_SERVICE_ACCOUNT_JSON;
    const sheetId = context.env.LEADS_SHEET_ID;

    // Debug: check what we have
    if (!saJson) {
      return new Response(JSON.stringify({ 
        error: "missing GOOGLE_SERVICE_ACCOUNT_JSON",
        envKeys: Object.keys(context.env || {})
      }), { status: 500, headers: corsHeaders });
    }
    if (!sheetId) {
      return new Response(JSON.stringify({ 
        error: "missing LEADS_SHEET_ID",
        envKeys: Object.keys(context.env || {})
      }), { status: 500, headers: corsHeaders });
    }

    let sa;
    try {
      sa = JSON.parse(saJson);
    } catch (e) {
      return new Response(JSON.stringify({ 
        error: "invalid JSON in GOOGLE_SERVICE_ACCOUNT_JSON",
        parseError: e.message
      }), { status: 500, headers: corsHeaders });
    }

    // Get access token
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
      return new Response(JSON.stringify({ error: "sheets api error", detail: err }), {
        status: 500, headers: corsHeaders
      });
    }

    return new Response(JSON.stringify({ ok: true }), { headers: corsHeaders });

  } catch (e) {
    return new Response(JSON.stringify({ error: e.message, stack: e.stack }), {
      status: 500, headers: corsHeaders
    });
  }
}

// Handle CORS preflight
export async function onRequestOptions() {
  return new Response(null, {
    headers: {
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Methods": "POST, OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type"
    }
  });
}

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
  if (!tokenData.access_token) {
    throw new Error("Failed to get access token: " + JSON.stringify(tokenData));
  }
  return tokenData.access_token;
}

async function signJwt(header, payload, privateKeyPem) {
  const b64url = (str) => btoa(str).replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");
  
  const b64Header = b64url(JSON.stringify(header));
  const b64Payload = b64url(JSON.stringify(payload));
  const signingInput = `${b64Header}.${b64Payload}`;

  // Import private key
  const pemContents = privateKeyPem
    .replace("-----BEGIN PRIVATE KEY-----", "")
    .replace("-----END PRIVATE KEY-----", "")
    .replace(/\\n/g, "")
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
    new TextEncoder().encode(signingInput)
  );

  const b64Sig = b64url(String.fromCharCode(...new Uint8Array(signature)));

  return `${signingInput}.${b64Sig}`;
}
