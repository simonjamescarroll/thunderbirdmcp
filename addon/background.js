/* Transport: one native-messaging port to the thunderbird-mcp bridge host.
 *
 * Thunderbird starts the host program when the port is opened. Requests arrive
 * as {type:"request", id, op, params}; each is answered with
 * {type:"response", id, ok, result | error}. Folder and message changes are
 * pushed as {type:"event", event, data}. Nothing else leaves the add-on, and
 * it makes no network connections. */

"use strict";

const HOST = "thunderbird_mcp_bridge";
const PROTOCOL = 1;
const RECONNECT_ALARM = "bridge-reconnect";
// Thunderbird refuses to read native-host messages above 1 MiB and the host
// applies the same bound to ours; stay clearly below it.
const MAX_MESSAGE_BYTES = 900 * 1024;

let port = null;

function post(message) {
  if (!port) {
    return;
  }
  try {
    port.postMessage(message);
  } catch (error) {
    console.warn("thunderbird-mcp bridge: could not post a message", error);
  }
}

async function handleRequest(message) {
  const id = message.id;
  let response;
  try {
    const operation = Object.hasOwn(OPERATIONS, message.op) ? OPERATIONS[message.op] : null;
    if (!operation) {
      throw new BridgeError("unknown_operation", `The add-on does not implement ${String(message.op).slice(0, 64)}.`);
    }
    const params = message.params && typeof message.params == "object" ? message.params : {};
    response = { type: "response", id, ok: true, result: await operation(params) };
  } catch (error) {
    response = {
      type: "response",
      id,
      ok: false,
      error: {
        code: error instanceof BridgeError ? error.code : "thunderbird_error",
        message: String(error?.message ?? error).slice(0, 1000),
      },
    };
  }
  if (new TextEncoder().encode(JSON.stringify(response)).length > MAX_MESSAGE_BYTES) {
    response = {
      type: "response",
      id,
      ok: false,
      error: { code: "response_too_large", message: "The answer exceeds the bridge's message limit; ask for less." },
    };
  }
  post(response);
}

function connect() {
  if (port) {
    return;
  }
  let candidate;
  try {
    candidate = messenger.runtime.connectNative(HOST);
  } catch (error) {
    scheduleReconnect();
    return;
  }
  port = candidate;
  candidate.onMessage.addListener(message => {
    if (message && message.type == "request" && typeof message.id == "string") {
      handleRequest(message);
    }
  });
  candidate.onDisconnect.addListener(() => {
    if (port === candidate) {
      port = null;
    }
    // Usually the native host is not installed (thunderbird-mcp-setup --bridge).
    scheduleReconnect();
  });
  messenger.alarms.clear(RECONNECT_ALARM);
  messenger.runtime.getBrowserInfo().then(info => {
    post({
      type: "hello",
      protocol: PROTOCOL,
      session: SESSION,
      addon_version: messenger.runtime.getManifest().version,
      thunderbird: { name: info.name, version: info.version },
    });
  });
}

function scheduleReconnect() {
  // An open native port keeps this background page alive; without one it is
  // suspended, and the alarm wakes it to try again.
  messenger.alarms.create(RECONNECT_ALARM, { delayInMinutes: 1 });
}

function emit(event, folder, extra = {}) {
  if (!port || !folder) {
    return;
  }
  post({ type: "event", event, data: { folder: folderRow(folder), ...extra } });
}

// Listeners are registered at the top level so that they persist across
// background suspensions. Events carry folder coordinates and counts only.
messenger.messages.onNewMailReceived.addListener((folder, list) => {
  emit("new_mail", folder, { count: list.messages.length });
}, true);
messenger.folders.onFolderInfoChanged.addListener((folder, info) => {
  emit("folder_info", folder, { total: info.totalMessageCount ?? null, unread: info.unreadMessageCount ?? null });
});
messenger.messages.onMoved.addListener((original, moved) => {
  emit("messages_moved", original.messages[0]?.folder, { count: original.messages.length });
  emit("messages_moved", moved.messages[0]?.folder, { count: moved.messages.length });
});
messenger.messages.onCopied.addListener((original, copied) => {
  emit("messages_copied", copied.messages[0]?.folder, { count: copied.messages.length });
});
messenger.messages.onDeleted.addListener(list => {
  emit("messages_deleted", list.messages[0]?.folder, { count: list.messages.length });
});
messenger.folders.onCreated.addListener(folder => emit("folder_created", folder));
messenger.folders.onRenamed.addListener((original, renamed) => {
  emit("folder_deleted", original);
  emit("folder_renamed", renamed);
});
messenger.folders.onDeleted.addListener(folder => emit("folder_deleted", folder));

messenger.alarms.onAlarm.addListener(alarm => {
  if (alarm.name == RECONNECT_ALARM) {
    connect();
  }
});

connect();
