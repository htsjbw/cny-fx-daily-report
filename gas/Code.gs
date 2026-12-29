/**
 * Optional Google Apps Script Web App for Daily CNY FX Report delivery & inbox verification.
 *
 * Required setup in script.google.com:
 * 1. Enable "Gmail API" under Services (+).
 * 2. In Project Settings -> Script Properties, add:
 *    - FX_WEBHOOK_SECRET: a strong random token matching your GitHub Secret
 *    - FX_RECIPIENTS: comma-separated recipients (e.g. you@example.com,backup@example.com)
 *    - FX_ALERT_EMAIL (optional): address for checkDailyHealth alerts (defaults to Session active user)
 * 3. Deploy -> New deployment -> Web app:
 *    - Execute as: Me
 *    - Who has access: Anyone
 */

var SUBJECT_PREFIX = "澳元、日元、美元、加元兑人民币｜";
var LEGACY_SUBJECT_PREFIX = "澳元兑人民币｜";

function constantTimeEqual_(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  var len = Math.max(a.length, b.length);
  var diff = a.length ^ b.length;
  for (var i = 0; i < len; i++) {
    var ca = i < a.length ? a.charCodeAt(i) : 0;
    var cb = i < b.length ? b.charCodeAt(i) : 0;
    diff |= ca ^ cb;
  }
  return diff === 0;
}

function jsonResponse_(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

function findExistingSentMessage_(reportDate, subject) {
  var candidates = [subject];
  if (reportDate) {
    var current = SUBJECT_PREFIX + reportDate;
    var legacy = LEGACY_SUBJECT_PREFIX + reportDate;
    if (candidates.indexOf(current) === -1) candidates.push(current);
    if (candidates.indexOf(legacy) === -1) candidates.push(legacy);
  }
  var query = "in:sent (" + candidates.map(function (s) {
    return 'subject:"' + s.replace(/"/g, '\\"') + '"';
  }).join(" OR ") + ")";

  var threads = GmailApp.search(query, 0, 10);
  for (var i = 0; i < threads.length; i++) {
    var msgs = threads[i].getMessages();
    for (var j = msgs.length - 1; j >= 0; j--) {
      if (candidates.indexOf(msgs[j].getSubject()) !== -1) {
        return msgs[j];
      }
    }
  }
  return null;
}

function findLatestSentBySubject_(subject, minTimestampMs) {
  var query = 'in:sent subject:"' + subject.replace(/"/g, '\\"') + '"';
  var threads = GmailApp.search(query, 0, 10);
  var bestMsg = null;
  var bestTime = 0;
  for (var i = 0; i < threads.length; i++) {
    var msgs = threads[i].getMessages();
    for (var j = 0; j < msgs.length; j++) {
      var m = msgs[j];
      var ts = m.getDate().getTime();
      if (m.getSubject() === subject && ts >= minTimestampMs && ts >= bestTime) {
        bestMsg = m;
        bestTime = ts;
      }
    }
  }
  return bestMsg;
}

function isMessageInPrimaryInbox_(subject, messageId) {
  var query = 'in:inbox category:primary subject:"' + subject.replace(/"/g, '\\"') + '"';
  var threads = GmailApp.search(query, 0, 10);
  for (var i = 0; i < threads.length; i++) {
    var msgs = threads[i].getMessages();
    for (var j = 0; j < msgs.length; j++) {
      if (msgs[j].getId() === messageId) {
        return true;
      }
    }
  }
  return false;
}

function ensurePrimaryInboxLabels_(subject, messageId) {
  var inPrimary = isMessageInPrimaryInbox_(subject, messageId);
  var labelIds = [];
  var modified = false;

  if (typeof Gmail !== "undefined" && Gmail.Users && Gmail.Users.Messages) {
    var meta = Gmail.Users.Messages.get("me", messageId, { format: "minimal" });
    labelIds = meta.labelIds || [];
    if (!inPrimary) {
      var toAdd = [];
      if (labelIds.indexOf("INBOX") === -1) toAdd.push("INBOX");
      if (labelIds.indexOf("CATEGORY_PERSONAL") === -1) toAdd.push("CATEGORY_PERSONAL");
      if (toAdd.length > 0) {
        Gmail.Users.Messages.modify({ addLabelIds: toAdd }, "me", messageId);
        modified = true;
        Utilities.sleep(1500);
        inPrimary = isMessageInPrimaryInbox_(subject, messageId);
        meta = Gmail.Users.Messages.get("me", messageId, { format: "minimal" });
        labelIds = meta.labelIds || [];
      }
    }
  } else if (!inPrimary) {
    var msg = GmailApp.getMessageById(messageId);
    if (msg) {
      msg.getThread().moveToInbox();
      modified = true;
      Utilities.sleep(1500);
      inPrimary = isMessageInPrimaryInbox_(subject, messageId);
    }
  }

  return {
    inPrimaryInbox: inPrimary,
    modifiedLabels: modified,
    labelIds: labelIds,
  };
}

function doPost(e) {
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(30000)) {
    return jsonResponse_({ ok: false, error: "Could not acquire script lock" });
  }
  try {
    if (!e || !e.postData || !e.postData.contents) {
      return jsonResponse_({ ok: false, error: "Empty request body" });
    }
    var payload = JSON.parse(e.postData.contents);
    var props = PropertiesService.getScriptProperties();
    var expectedSecret = props.getProperty("FX_WEBHOOK_SECRET") || "";
    if (!expectedSecret || !constantTimeEqual_(String(payload.secret || ""), expectedSecret)) {
      return jsonResponse_({ ok: false, error: "Unauthorized" });
    }

    var to = String(payload.to || props.getProperty("FX_RECIPIENTS") || "").trim();
    var subject = String(payload.subject || "").trim();
    var textBody = String(payload.textBody || "");
    var htmlBody = String(payload.htmlBody || "");
    var reportDate = String(payload.reportDate || "").trim();
    if (!to || !subject || !htmlBody) {
      return jsonResponse_({ ok: false, error: "Missing to, subject, or htmlBody" });
    }

    var existing = findExistingSentMessage_(reportDate, subject);
    if (existing) {
      return jsonResponse_({
        ok: true,
        status: "skipped_duplicate",
        existingMessageId: existing.getId(),
        existingSubject: existing.getSubject(),
      });
    }

    var startedAt = Date.now() - 10000;
    var options = { htmlBody: htmlBody };
    if (payload.pngBase64 && payload.pngFilename) {
      var bytes = Utilities.base64Decode(payload.pngBase64);
      var blob = Utilities.newBlob(bytes, "image/png", String(payload.pngFilename));
      options.inlineImages = { "fx-chart": blob };
    }

    GmailApp.sendEmail(to, subject, textBody, options);
    Utilities.sleep(3000);

    var sentMsg = findLatestSentBySubject_(subject, startedAt);
    if (!sentMsg) {
      return jsonResponse_({
        ok: true,
        status: "sent_unverified_inbox",
        warning: "Email sent but could not locate sent message within 3s for inbox verification",
      });
    }

    var verify = ensurePrimaryInboxLabels_(subject, sentMsg.getId());
    return jsonResponse_({
      ok: true,
      status: "sent",
      messageId: sentMsg.getId(),
      subject: subject,
      inPrimaryInbox: verify.inPrimaryInbox,
      modifiedLabels: verify.modifiedLabels,
      labelIds: verify.labelIds,
    });
  } catch (err) {
    return jsonResponse_({ ok: false, error: String(err && err.stack ? err.stack : err) });
  } finally {
    lock.releaseLock();
  }
}

/**
 * Optional: attach a daily time-driven trigger around 09:45 Asia/Shanghai
 * to alert your mailbox if today's report has not been sent.
 */
function checkDailyHealth() {
  var props = PropertiesService.getScriptProperties();
  var alertEmail = (props.getProperty("FX_ALERT_EMAIL") || Session.getActiveUser().getEmail() || "").trim();
  if (!alertEmail) return;

  var today = Utilities.formatDate(new Date(), "Asia/Shanghai", "yyyy-MM-dd");
  var subject = SUBJECT_PREFIX + today;
  var existing = findExistingSentMessage_(today, subject);
  if (!existing) {
    GmailApp.sendEmail(
      alertEmail,
      "[告警] 今日汇率日报暂未发出｜" + today,
      "截至北京时间 " + Utilities.formatDate(new Date(), "Asia/Shanghai", "HH:mm") +
        "，已发送邮件中尚未发现主题为「" + subject + "」的日报，请检查定时任务运行日志。"
    );
  }
}
