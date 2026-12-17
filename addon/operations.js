/* Operations the bridge can execute. Each takes the request's params and
 * returns a plain JSON object. Only official MailExtension APIs are used.
 *
 * The add-on decides nothing: which operations a caller may run, and on which
 * accounts, is enforced by thunderbird-mcp's policy layer before a request is
 * sent. The checks below only refuse requests that cannot be executed as
 * stated (unknown message, wrong account, stale session). */

"use strict";

const LIMITS = Object.freeze({
  results: 100,
  scanned: 200000,
  bodyChars: 50000,
  attachments: 100,
  addresses: 100,
  searchMs: 60000,
});

// Message IDs are only meaningful to this background instance.
const SESSION = crypto.randomUUID().replaceAll("-", "").slice(0, 16);

class BridgeError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

function clampInt(value, low, high, fallback) {
  const number = Number.isFinite(value) ? Math.trunc(value) : fallback;
  return Math.min(high, Math.max(low, number));
}

function folderRow(folder) {
  if (!folder) {
    return null;
  }
  return {
    folder_id: folder.id ?? null,
    account_id: folder.accountId ?? null,
    path: folder.path ?? null,
    name: folder.name ?? null,
    special_use: folder.specialUse ?? [],
  };
}

function headerRow(header) {
  return {
    id: header.id,
    date: header.date instanceof Date ? header.date.toISOString() : null,
    from: header.author ?? "",
    to: (header.recipients ?? []).slice(0, LIMITS.addresses),
    cc: (header.ccList ?? []).slice(0, LIMITS.addresses),
    subject: header.subject ?? "",
    message_id: header.headerMessageId ? `<${header.headerMessageId}>` : null,
    read: header.read ?? null,
    flagged: !!header.flagged,
    tags: header.tags ?? [],
    size: header.size ?? null,
    folder: folderRow(header.folder),
  };
}

function requireSession(params) {
  if (params.session !== SESSION) {
    throw new BridgeError(
      "stale_reference",
      "This reference belongs to an earlier Thunderbird session; search again."
    );
  }
}

async function messageForRequest(params) {
  requireSession(params);
  if (!Number.isInteger(params.message_id)) {
    throw new BridgeError("invalid_request", "message_id must be an integer.");
  }
  let header;
  try {
    header = await messenger.messages.get(params.message_id);
  } catch (error) {
    throw new BridgeError("message_not_found", "Thunderbird no longer knows this message; search again.");
  }
  if (params.expected_account_id && header.folder?.accountId !== params.expected_account_id) {
    throw new BridgeError("account_mismatch", "The message is not in the referenced account.");
  }
  return header;
}

async function opStatus() {
  const [info, accounts] = await Promise.all([
    messenger.runtime.getBrowserInfo(),
    messenger.accounts.list(false),
  ]);
  const manifest = messenger.runtime.getManifest();
  return {
    session: SESSION,
    thunderbird: { name: info.name, version: info.version, build_id: info.buildID },
    addon: {
      id: messenger.runtime.id,
      version: manifest.version,
      manifest_version: manifest.manifest_version,
    },
    capabilities: Object.keys(OPERATIONS),
    accounts: accounts.map(account => ({
      account_id: account.id,
      name: account.name,
      type: account.type,
      identities: (account.identities ?? []).map(identity => ({
        identity_id: identity.id,
        email: identity.email ?? "",
        name: identity.name ?? "",
      })),
    })),
  };
}

async function resolveFolderId(params) {
  if (params.folder_id) {
    return params.folder_id;
  }
  if (!params.folder_path) {
    return null;
  }
  const path = params.folder_path.startsWith("/") ? params.folder_path : "/" + params.folder_path;
  const folders = await messenger.folders.query({ accountId: params.account_id, path });
  if (folders.length != 1) {
    throw new BridgeError("folder_not_found", `No folder ${path} in account ${params.account_id}.`);
  }
  return folders[0].id;
}

function headerMatches(header, terms) {
  if (terms.length == 0) {
    return true;
  }
  const text = [
    header.subject ?? "",
    header.author ?? "",
    ...(header.recipients ?? []),
    ...(header.ccList ?? []),
  ].join("\n").toLowerCase();
  return terms.every(term => text.includes(term));
}

/* messages.query scans Thunderbird's message databases folder by folder; it is
 * not a server-side search and returns matches in folder order, usually oldest
 * first. Header mode filters here so that matching is case-insensitive and
 * covers sender and recipients; body mode hands the text to Thunderbird
 * (queryInfo.fullText), which may have to read or download message bodies.
 * Every match is considered and only the newest are kept. The scan stops at
 * the time limit; the answer then says why and in which folder it stopped. */
async function opSearch(params) {
  const limit = clampInt(params.limit, 1, LIMITS.results, 20);
  const deadline = Date.now() + clampInt(params.time_limit_ms, 1000, LIMITS.searchMs, 15000);
  const query = typeof params.query == "string" ? params.query.trim() : "";
  const queryInfo = { messagesPerPage: 100, autoPaginationTimeout: 500 };
  if (params.account_id) {
    queryInfo.accountId = params.account_id;
  }
  const folderId = await resolveFolderId(params);
  if (folderId) {
    queryInfo.folderId = folderId;
  }
  if (Number.isFinite(params.from_ms)) {
    queryInfo.fromDate = new Date(params.from_ms);
  }
  if (Number.isFinite(params.to_ms)) {
    queryInfo.toDate = new Date(params.to_ms);
  }
  if (typeof params.unread == "boolean") {
    queryInfo.read = !params.unread;
  }
  if (typeof params.flagged == "boolean") {
    queryInfo.flagged = params.flagged;
  }
  if (params.sender) {
    queryInfo.author = params.sender;
  }
  if (params.recipient) {
    queryInfo.recipients = params.recipient;
  }
  let terms = [];
  if (query && params.body) {
    queryInfo.fullText = query;
  } else if (query) {
    terms = query.toLowerCase().split(/\s+/).filter(Boolean);
  }

  const newestFirst = (a, b) => (b.date?.getTime() ?? 0) - (a.date?.getTime() ?? 0);
  // Holds the newest matches seen so far: never more than twice the limit.
  let newest = [];
  let scanned = 0;
  let matched = 0;
  let stopped = null;
  let lastFolder = null;
  let page = await messenger.messages.query(queryInfo);
  for (;;) {
    for (const header of page.messages) {
      scanned++;
      lastFolder = header.folder ?? lastFolder;
      if (!headerMatches(header, terms)) {
        continue;
      }
      matched++;
      newest.push(header);
      if (newest.length >= 2 * limit) {
        newest = newest.sort(newestFirst).slice(0, limit);
      }
    }
    if (!page.id) {
      break;
    }
    if (Date.now() >= deadline) {
      stopped = "time_limit";
    } else if (scanned >= LIMITS.scanned) {
      stopped = "scan_limit";
    }
    if (stopped) {
      await messenger.messages.abortList(page.id).catch(() => {});
      break;
    }
    page = await messenger.messages.continueList(page.id);
  }
  return {
    session: SESSION,
    messages: newest.sort(newestFirst).slice(0, limit).map(headerRow),
    matched,
    scanned,
    complete: !stopped,
    stopped,
    stopped_in: stopped ? folderRow(lastFolder) : null,
  };
}

function firstHeader(headers, name) {
  const values = headers?.[name];
  return Array.isArray(values) && values.length > 0 ? String(values[0]) : null;
}

function isAttachmentPart(part) {
  const disposition = firstHeader(part.headers, "content-disposition") ?? "";
  return !!part.name || disposition.trim().toLowerCase().startsWith("attachment");
}

function findTextPart(part, contentType) {
  if (!part || isAttachmentPart(part)) {
    return null;
  }
  if ((part.contentType ?? "").toLowerCase() == contentType && typeof part.body == "string") {
    return part;
  }
  for (const child of part.parts ?? []) {
    const found = findTextPart(child, contentType);
    if (found) {
      return found;
    }
  }
  return null;
}

/* Reads through messages.get/getFull/listAttachments only. None of them marks
 * a message read; the read flag is compared before and after to report that. */
async function opGetMessage(params) {
  const header = await messageForRequest(params);
  const maxChars = clampInt(params.max_body_chars, 0, LIMITS.bodyChars, 8000);
  // decrypt:false keeps an unattended read from prompting for a passphrase.
  const full = await messenger.messages.getFull(header.id, { decrypt: false });
  const encrypted = full.decryptionStatus == "skipped" || full.decryptionStatus == "fail";

  let body = "";
  let format = "none";
  const plain = findTextPart(full, "text/plain");
  if (plain) {
    body = plain.body;
    format = "plain";
  } else {
    const html = findTextPart(full, "text/html");
    if (html) {
      body = await messenger.messengerUtilities.convertToPlainText(html.body);
      format = "html-converted";
    }
  }
  const bodyChars = body.length;

  const attachments = await messenger.messages.listAttachments(header.id);
  const after = await messenger.messages.get(header.id);
  const top = full.headers ?? {};
  const row = headerRow(header);
  return {
    session: SESSION,
    id: header.id,
    account_id: header.folder?.accountId ?? null,
    folder: header.folder?.path ?? null,
    folder_id: header.folder?.id ?? null,
    headers: {
      from: row.from,
      to: row.to,
      cc: row.cc,
      bcc: (header.bccList ?? []).slice(0, LIMITS.addresses),
      subject: row.subject,
      date: row.date,
      message_id: row.message_id,
      reply_to: firstHeader(top, "reply-to"),
      in_reply_to: firstHeader(top, "in-reply-to"),
      references: firstHeader(top, "references"),
      list_id: firstHeader(top, "list-id"),
    },
    read: after.read ?? null,
    read_state_unchanged: header.read === after.read,
    flagged: row.flagged,
    tags: row.tags,
    size: row.size,
    body: body.slice(0, maxChars),
    body_format: format,
    body_chars: bodyChars,
    body_truncated: bodyChars > maxChars,
    encrypted,
    attachments: attachments.slice(0, LIMITS.attachments).map(attachment => ({
      name: attachment.name,
      content_type: attachment.contentType,
      size: attachment.size,
      part: attachment.partName,
      inline: (attachment.contentDisposition ?? "").toLowerCase() == "inline",
    })),
    attachments_truncated: attachments.length > LIMITS.attachments,
  };
}

function stringList(value) {
  return Array.isArray(value)
    ? value.filter(item => typeof item == "string").slice(0, LIMITS.addresses)
    : [];
}

async function chooseIdentity(params, original) {
  const accounts = await messenger.accounts.list(false);
  const owners = new Map();
  for (const account of accounts) {
    for (const identity of account.identities ?? []) {
      owners.set(identity.id, account.id);
    }
  }
  if (params.identity_id) {
    if (!owners.has(params.identity_id)) {
      throw new BridgeError("identity_not_found", "Thunderbird has no such identity.");
    }
    if (params.account_id && owners.get(params.identity_id) != params.account_id) {
      throw new BridgeError("identity_mismatch", "The identity does not belong to the selected account.");
    }
    return { identityId: params.identity_id, owners };
  }
  // Without an explicit choice Thunderbird uses the default identity even for
  // a reply, so prefer the account that holds the original message.
  const accountId = params.account_id ?? original?.folder?.accountId ?? null;
  const account = accounts.find(item => item.id == accountId);
  const identityId = account?.identities?.[0]?.id ?? null;
  if (!identityId && params.require_account_identity) {
    throw new BridgeError("no_identity", "The selected account has no sending identity.");
  }
  return { identityId, owners };
}

/* Opens a compose window for the user to review, optionally saving it as a
 * draft. There is no send operation, and the manifest does not request the
 * compose.send permission, so Thunderbird itself would refuse one. */
async function opCompose(params) {
  const mode = params.mode;
  if (!["new", "reply", "reply_all", "forward"].includes(mode)) {
    throw new BridgeError("invalid_request", "Unknown compose mode.");
  }
  if (params.save_as_draft && params.require_account_identity) {
    // The folder a draft is saved in is a setting of the identity that no
    // official API exposes; it can lie in another account.
    throw new BridgeError(
      "draft_destination_unknown",
      "The folder Thunderbird would save this draft in cannot be determined beforehand."
    );
  }
  const original = mode == "new" ? null : await messageForRequest(params);
  const { identityId, owners } = await chooseIdentity(params, original);
  const text = typeof params.body == "string" ? params.body : "";

  // Plain text only: with HTML the generated quote would have to be edited as markup.
  const details = { isPlainText: true };
  if (identityId) {
    details.identityId = identityId;
  }
  for (const field of ["to", "cc", "bcc"]) {
    const values = stringList(params[field]);
    if (values.length > 0) {
      details[field] = values;
    }
  }
  if (typeof params.subject == "string") {
    details.subject = params.subject;
  }

  let tab;
  if (mode == "new") {
    details.plainTextBody = text;
    tab = await messenger.compose.beginNew(details);
  } else if (mode == "forward") {
    tab = await messenger.compose.beginForward(original.id, "forwardInline", details);
  } else {
    tab = await messenger.compose.beginReply(
      original.id, mode == "reply_all" ? "replyToAll" : "replyToSender", details);
  }

  try {
    if (mode != "new" && text) {
      // Body details replace the whole editor content, so the quoted original
      // Thunderbird generated is read back and kept below the new text.
      const generated = await messenger.compose.getComposeDetails(tab.id);
      const quoted = (generated.plainTextBody ?? "").replace(/^(\s*\n)+/, "");
      await messenger.compose.setComposeDetails(tab.id, { plainTextBody: text + "\n\n" + quoted });
    }
    const composed = await messenger.compose.getComposeDetails(tab.id);
    const identityAccount = owners.get(composed.identityId) ?? null;
    if (params.require_account_identity && identityAccount != params.account_id) {
      throw new BridgeError("identity_mismatch", "Thunderbird selected an identity of another account.");
    }
    const result = {
      session: SESSION,
      sent: false,
      identity_id: composed.identityId ?? null,
      identity_account_id: identityAccount,
      from: composed.from ?? null,
      to: stringList(composed.to),
      cc: stringList(composed.cc),
      bcc: stringList(composed.bcc),
      subject: composed.subject ?? "",
      draft: null,
      window_open: true,
    };
    if (params.save_as_draft) {
      const saved = await messenger.compose.saveMessage(tab.id, { mode: "draft" });
      result.draft = saved.messages?.[0] ? headerRow(saved.messages[0]) : null;
      await messenger.windows.remove(tab.windowId);
      result.window_open = false;
    }
    return result;
  } catch (error) {
    // A window that could not be prepared as requested is not left behind.
    await messenger.windows.remove(tab.windowId).catch(() => {});
    throw error;
  }
}

const OPERATIONS = Object.freeze({
  status: opStatus,
  search: opSearch,
  get_message: opGetMessage,
  compose: opCompose,
});
