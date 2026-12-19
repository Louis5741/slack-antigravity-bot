/**
 * Google Apps Script Web App bridge for waking Meta Muse via Muse Mail (@muse.ai).
 *
 * Why use this on GCP e2-micro?
 * GCP Compute Engine blocks outbound SMTP ports (25/465/587) by default.
 * Posting HTTPS JSON (port 443) to this Apps Script Web App sends mail from your
 * verified Gmail address without opening SMTP ports or paying for any relay.
 *
 * Deployment (takes ~2 minutes):
 * 1. Go to https://script.google.com and create a new project.
 * 2. Paste this file into Code.gs.
 * 3. (Recommended) Project Settings -> Script Properties -> Add:
 *      MUSE_WEBHOOK_SECRET = <your random secret string>
 *    (Or replace DEFAULT_SECRET below directly.)
 * 4. Deploy -> New deployment -> Select type: Web app
 *    - Execute as: Me
 *    - Who has access: Anyone
 * 5. Copy the Web App URL (ends with /exec) into your bot's .env:
 *      MUSE_WEBHOOK_URL=https://script.google.com/macros/s/.../exec
 *      MUSE_WEBHOOK_SECRET=<same secret>
 */

const DEFAULT_SECRET = "REPLACE_WITH_YOUR_SECRET";

function _jsonResponse(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

function doPost(e) {
  try {
    const payload = JSON.parse((e && e.postData && e.postData.contents) || "{}");
    const props = PropertiesService.getScriptProperties();
    const expectedSecret = props.getProperty("MUSE_WEBHOOK_SECRET") || DEFAULT_SECRET;

    if (!expectedSecret || expectedSecret === "REPLACE_WITH_YOUR_SECRET") {
      return _jsonResponse({ ok: false, error: "Server secret is not configured" });
    }
    if (String(payload.secret || "") !== expectedSecret) {
      return _jsonResponse({ ok: false, error: "Unauthorized" });
    }

    const to = String(payload.to || "").trim();
    if (!to || !to.toLowerCase().endsWith("@muse.ai")) {
      return _jsonResponse({ ok: false, error: "Recipient must be an @muse.ai address" });
    }

    const subject = String(payload.subject || "[Slack Muse]").trim();
    const body = String(payload.body || "");
    if (!body) {
      return _jsonResponse({ ok: false, error: "Empty body" });
    }

    MailApp.sendEmail(to, subject, body);
    return _jsonResponse({ ok: true });
  } catch (err) {
    return _jsonResponse({ ok: false, error: String(err) });
  }
}
