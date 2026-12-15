/**
 * Mahakaal Tennis volume bridge.
 *
 * Apps Script runs once per minute. It reads Skyfair247 event identity and
 * obtains traded-volume fields from the configured provider API, then POSTs
 * the snapshot to Railway. This script NEVER sends Telegram messages.
 *
 * Configure these Script Properties:
 *   RAILWAY_BASE_URL       https://YOUR-RAILWAY-DOMAIN
 *   VOLUME_PUSH_SECRET     Same value as Railway VOLUME_PUSH_SECRET
 *   VOLUME_API_URL         Provider endpoint accepting ?event_id=...
 *   VOLUME_API_KEY         Provider key (if required)
 *   VOLUME_API_KEY_HEADER  Optional; defaults to Authorization
 *   VOLUME_API_KEY_PREFIX  Optional; defaults to "Bearer "
 *
 * Provider JSON contract (root object or its "data" object):
 *   player1_back, player1_lay, player2_back, player2_lay, currency:"GBP"
 * Map provider-specific field names inside normalizeProviderVolume().
 */

const MAHAKAAL_SKYFAIR_URL =
  "https://sky.api247.live/api8/getskyfairallevents/2";

function installMahakaalTrigger() {
  ScriptApp.getProjectTriggers().forEach(function (trigger) {
    if (trigger.getHandlerFunction() === "runMahakaalBridge") {
      ScriptApp.deleteTrigger(trigger);
    }
  });
  ScriptApp.newTrigger("runMahakaalBridge")
    .timeBased()
    .everyMinutes(1)
    .create();
  Logger.log("Mahakaal bridge trigger installed: every 1 minute.");
}

function runMahakaalBridge() {
  const props = PropertiesService.getScriptProperties();
  const railwayBase = requiredProperty_(props, "RAILWAY_BASE_URL").replace(/\/+$/, "");
  const pushSecret = requiredProperty_(props, "VOLUME_PUSH_SECRET");
  const providerUrl = requiredProperty_(props, "VOLUME_API_URL");

  const boardResponse = UrlFetchApp.fetch(MAHAKAAL_SKYFAIR_URL, {
    method: "get",
    muteHttpExceptions: true,
    headers: {
      "Accept": "application/json",
      "Cache-Control": "no-cache"
    }
  });
  if (boardResponse.getResponseCode() !== 200) {
    throw new Error("Skyfair feed HTTP " + boardResponse.getResponseCode());
  }

  const board = JSON.parse(boardResponse.getContentText());
  if (!board || !Array.isArray(board["2"])) {
    throw new Error("Unexpected Skyfair response: expected array at key 2.");
  }

  let sent = 0;
  board["2"].forEach(function (row) {
    if (!row || typeof row !== "object") return;
    const eventId = String(row.eventId || "").trim();
    const player1 = String(row.runnerName1 || "").trim();
    const player2 = String(row.runnerName2 || "").trim();
    if (!eventId || !player1 || !player2) return;

    const score = String(row.score || "").trim();
    const status = getSkyfairStatus_(row, score);
    // Query markets for live events and completed events that had reached 1-1.
    if (status !== "live" && status !== "finished") return;
    if (!isRelevantDecidingMatch_(score, status)) return;

    const provider = fetchProviderVolume_(providerUrl, eventId, props);
    if (!provider) return;
    const volume = normalizeProviderVolume(provider);
    if (volume.currency !== "GBP") {
      Logger.log("Skipped non-GBP provider response for event " + eventId);
      return;
    }

    const payload = {
      event_id: eventId,
      player1: player1,
      player2: player2,
      tournament: String(row.CompetionName || "").trim(),
      score: score,
      status: status,
      player1_back: volume.player1_back,
      player1_lay: volume.player1_lay,
      player2_back: volume.player2_back,
      player2_lay: volume.player2_lay,
      currency: "GBP",
      provider_updated_at: volume.updated_at || ""
    };

    const result = UrlFetchApp.fetch(railwayBase + "/volume-update", {
      method: "post",
      contentType: "application/json",
      payload: JSON.stringify(payload),
      muteHttpExceptions: true,
      headers: { "X-Mahakaal-Secret": pushSecret }
    });
    const code = result.getResponseCode();
    if (code < 200 || code >= 300) {
      Logger.log("Railway rejected event " + eventId + ": HTTP " + code);
      return;
    }
    sent++;
  });
  Logger.log("Mahakaal volume snapshots delivered to Railway: " + sent);
}

function testMahakaalRailwayConnection() {
  const props = PropertiesService.getScriptProperties();
  const base = requiredProperty_(props, "RAILWAY_BASE_URL").replace(/\/+$/, "");
  const response = UrlFetchApp.fetch(base + "/health", {
    method: "get",
    muteHttpExceptions: true
  });
  Logger.log("Railway health HTTP " + response.getResponseCode() + ": " +
    response.getContentText());
}

function fetchProviderVolume_(baseUrl, eventId, props) {
  const url = baseUrl + (baseUrl.indexOf("?") >= 0 ? "&" : "?") +
    "event_id=" + encodeURIComponent(eventId);
  const headers = { "Accept": "application/json" };
  const apiKey = String(props.getProperty("VOLUME_API_KEY") || "").trim();
  if (apiKey) {
    const headerName = String(props.getProperty("VOLUME_API_KEY_HEADER") || "Authorization").trim();
    const prefix = props.getProperty("VOLUME_API_KEY_PREFIX");
    headers[headerName] = (prefix === null ? "Bearer " : prefix) + apiKey;
  }
  const response = UrlFetchApp.fetch(url, {
    method: "get",
    muteHttpExceptions: true,
    headers: headers
  });
  if (response.getResponseCode() !== 200) {
    Logger.log("Volume provider HTTP " + response.getResponseCode() + " for " + eventId);
    return null;
  }
  const body = JSON.parse(response.getContentText());
  return body && body.data && typeof body.data === "object" ? body.data : body;
}

function normalizeProviderVolume(raw) {
  // Edit this adapter only if the chosen provider uses different field names.
  const result = {
    player1_back: Number(raw.player1_back),
    player1_lay: Number(raw.player1_lay),
    player2_back: Number(raw.player2_back),
    player2_lay: Number(raw.player2_lay),
    currency: String(raw.currency || "").toUpperCase(),
    updated_at: String(raw.updated_at || raw.timestamp || "")
  };
  ["player1_back", "player1_lay", "player2_back", "player2_lay"].forEach(function (key) {
    if (!Number.isFinite(result[key]) || result[key] < 0) {
      throw new Error("Provider response missing valid " + key);
    }
  });
  return result;
}

function getSkyfairStatus_(row, score) {
  const labels = [
    row.status, row.matchStatus, row.eventStatus, row.marketStatus, row.state
  ].map(function (x) { return String(x || "").toUpperCase().replace(/[\s-]/g, "_"); });
  if (labels.some(function (x) {
    return ["FINISHED", "SETTLED", "COMPLETED", "ENDED", "FT"].indexOf(x) >= 0;
  })) return "finished";
  const m = score.match(/^\s*\((\d+)\)\s*(\d+)\s*-\s*(\d+)\s*\((\d+)\)\s*$/);
  if (m && ((Number(m[1]) === 2 && Number(m[4]) <= 1) ||
            (Number(m[4]) === 2 && Number(m[1]) <= 1))) return "finished";
  if (String(row.isInPlay || "").toLowerCase() === "true" ||
      String(row.isInPlay || "") === "1" ||
      labels.some(function (x) { return ["LIVE", "IN_PLAY", "INPLAY", "SET_3", "DECIDING_SET"].indexOf(x) >= 0; })) {
    return "live";
  }
  return "scheduled";
}

function isRelevantDecidingMatch_(score, status) {
  const m = score.match(/^\s*\((\d+)\)\s*(\d+)\s*-\s*(\d+)\s*\((\d+)\)\s*$/);
  if (!m) return false;
  const sets1 = Number(m[1]);
  const sets2 = Number(m[4]);
  return (sets1 === 1 && sets2 === 1) ||
    (status === "finished" && ((sets1 === 2 && sets2 === 1) || (sets1 === 1 && sets2 === 2)));
}

function requiredProperty_(props, name) {
  const value = String(props.getProperty(name) || "").trim();
  if (!value) throw new Error("Missing Script Property: " + name);
  return value;
}
