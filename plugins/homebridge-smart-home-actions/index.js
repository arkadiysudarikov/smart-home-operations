"use strict";

const PLUGIN_NAME = "homebridge-smart-home-actions";
const PLATFORM_NAME = "SmartHomeActions";
const RETIRED_ACTION_IDS = new Set(["office-restart"]);
const DEFAULT_STARTUP_REPLAY_PROTECTION_MS = 60000;

const DEFAULT_ACTIONS = [
  { id: "ack-announcements", name: "Clear Announcements", path: "/action/acknowledge-announcements", timeoutMs: 10000 },
  { id: "check", name: "⚙️ Home Check", path: "/action/run-check", timeoutMs: 120000 },
  { id: "hb-restart", name: "⚙️ Restart Hub", path: "/action/restart-homebridge", timeoutMs: 5000 },
  { id: "mute-alerts", name: "⚙️ Pause Alerts", path: "/action/silence-alerts", timeoutMs: 120000 },
  { id: "refresh-sce", name: "⚙️ Refresh SCE", path: "/action/refresh-sce", timeoutMs: 120000 },
  { id: "reconcile-energy", name: "⚙️ Refresh Energy", path: "/action/reconcile-energy", timeoutMs: 120000 },
  { id: "alarm-refresh", name: "⚙️ Refresh Alarm", path: "/action/refresh-alarm-cache", timeoutMs: 120000 },
  { id: "garage-activity", name: "⚙️ Garage Timer", path: "/action/garage-activity", timeoutMs: 120000 },
  { id: "screens-awake", name: "⚙️ Screens Awake", path: "/action/screens-awake", timeoutMs: 5000 },
  { id: "screens-auto", name: "⚙️ Screens Auto", path: "/action/screens-auto", timeoutMs: 5000 },
  { id: "panel-home", name: "🛡️ Armed", path: "/action/panel-home", timeoutMs: 120000 },
  { id: "panel-stay", name: "🛡️ Armed Stay", path: "/action/panel-stay", timeoutMs: 120000 },
  { id: "panel-off", name: "🛡️ Off", path: "/action/panel-off", timeoutMs: 120000 },
];

function homeKitName(value) {
  const name = String(value ?? "").normalize("NFKD")
    .replace(/[^A-Za-z0-9 '\-.,()]/g, "")
    .replace(/\s+/g, " ").replace(/^[^A-Za-z0-9]+|[^A-Za-z0-9]+$/g, "");
  return name || "Smart Home Action";
}

function normalizeConfiguredActions(configuredActions) {
  const configured = Array.isArray(configuredActions) && configuredActions.length
    ? configuredActions.filter((action) => !RETIRED_ACTION_IDS.has(action.id))
    : [];
  const defaultsById = new Map(DEFAULT_ACTIONS.map((action) => [action.id, action]));
  const normalized = configured.map((action) => {
    const defaultAction = defaultsById.get(action.id);
    return defaultAction
      ? { ...defaultAction, ...action, name: defaultAction.name }
      : action;
  });
  const actionIds = new Set(normalized.map((action) => action.id || action.name));
  const missingDefaults = DEFAULT_ACTIONS.filter((action) => !actionIds.has(action.id));
  return normalized.length ? [...normalized, ...missingDefaults] : DEFAULT_ACTIONS;
}

function shouldSuppressStartupReplay(value, now, protectionUntil) {
  return Boolean(value) && Number.isFinite(protectionUntil) && now < protectionUntil;
}

module.exports = (homebridge) => {
  homebridge.registerPlatform(PLUGIN_NAME, PLATFORM_NAME, SmartHomeActionsPlatform);
};

class SmartHomeActionsPlatform {
  constructor(log, config, api) {
    this.log = log;
    this.config = config || {};
    this.api = api;
    this.Service = api.hap.Service;
    this.Characteristic = api.hap.Characteristic;
    this.accessories = new Map();
    this.baseUrl = (this.config.baseUrl || "http://127.0.0.1:18765").replace(/\/+$/, "");
    this.actions = this.configuredActions();
    this.startupReplayProtectionMs = Math.max(
      0,
      Number(this.config.startupReplayProtectionMs ?? DEFAULT_STARTUP_REPLAY_PROTECTION_MS),
    );
    this.startupReplayProtectionUntil = 0;

    this.api.on("didFinishLaunching", () => {
      this.startupReplayProtectionUntil = Date.now() + this.startupReplayProtectionMs;
      this.syncAccessories();
    });
  }

  configureAccessory(accessory) {
    this.accessories.set(accessory.UUID, accessory);
  }

  configuredActions() {
    return normalizeConfiguredActions(this.config.actions);
  }

  syncAccessories() {
    const activeUUIDs = new Set();

    for (const action of this.actions) {
      const uuid = this.api.hap.uuid.generate(`${PLUGIN_NAME}:${action.id || action.name}`);
      activeUUIDs.add(uuid);

      let accessory = this.accessories.get(uuid);
      if (!accessory) {
        accessory = new this.api.platformAccessory(homeKitName(action.name), uuid);
        accessory.context.action = action;
        this.api.registerPlatformAccessories(PLUGIN_NAME, PLATFORM_NAME, [accessory]);
      }

      if (accessory.displayName !== homeKitName(action.name)) {
        accessory.updateDisplayName(homeKitName(action.name));
      }
      accessory.context.action = action;
      this.configureSwitch(accessory);
      this.api.updatePlatformAccessories([accessory]);
    }

    const stale = [...this.accessories.values()].filter((accessory) => !activeUUIDs.has(accessory.UUID));
    if (stale.length) {
      this.api.unregisterPlatformAccessories(PLUGIN_NAME, PLATFORM_NAME, stale);
    }

    this.log.info(`Configured ${this.actions.length} Smart Home action switches.`);
  }

  configureSwitch(accessory) {
    const action = accessory.context.action;
    const service = accessory.getService(this.Service.Switch) || accessory.addService(this.Service.Switch, homeKitName(action.name));
    service.displayName = action.name;
    service.setCharacteristic(this.Characteristic.Name, homeKitName(action.name));
    service.addOptionalCharacteristic(this.Characteristic.ConfiguredName);
    service.setCharacteristic(this.Characteristic.ConfiguredName, action.name);

    accessory.getService(this.Service.AccessoryInformation)
      .setCharacteristic(this.Characteristic.Name, homeKitName(action.name))
      .setCharacteristic(this.Characteristic.Manufacturer, "Smart Home Monitor")
      .setCharacteristic(this.Characteristic.Model, "Local Action Switch")
      .setCharacteristic(this.Characteristic.SerialNumber, `smart-home-action-${action.id || action.name}`);

    const onCharacteristic = service.getCharacteristic(this.Characteristic.On);
    onCharacteristic.updateValue(false);
    onCharacteristic
      .removeAllListeners("get")
      .removeAllListeners("set")
      .on("get", (callback) => callback(null, false))
      .on("set", async (value, callback) => {
        if (!value) {
          callback(null);
          return;
        }

        if (shouldSuppressStartupReplay(value, Date.now(), this.startupReplayProtectionUntil)) {
          const remainingMs = Math.max(0, this.startupReplayProtectionUntil - Date.now());
          this.log.warn(
            `${action.name} ignored during startup replay protection (${Math.ceil(remainingMs / 1000)}s remaining).`,
          );
          onCharacteristic.updateValue(false);
          callback(null);
          return;
        }

        try {
          await this.runAction(action);
          callback(null);
        } catch (error) {
          this.log.error(`${action.name} failed: ${error.message}`);
          callback(error);
        } finally {
          setTimeout(() => {
            onCharacteristic.updateValue(false);
          }, Number(action.resetAfterMs || this.config.resetAfterMs || 1000));
        }
      });
  }

  async runAction(action) {
    const url = action.url || `${this.baseUrl}${action.path}`;
    const timeoutMs = Number(action.timeoutMs || this.config.timeoutMs || 120000);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);

    try {
      const response = await fetch(url, {
        method: action.method || "POST",
        signal: controller.signal,
        headers: {
          "X-Smart-Home-Source": PLUGIN_NAME,
          "X-Smart-Home-Reason": `homekit-switch:${action.id || "custom"}`,
        },
      });
      const body = await response.text().catch(() => "");

      if (!response.ok) {
        throw new Error(`HTTP ${response.status}${body ? `: ${body.slice(0, 200)}` : ""}`);
      }
      this.log.info(`${action.name} completed${this.summarizeResponse(body)}`);
    } finally {
      clearTimeout(timer);
    }
  }

  summarizeResponse(body) {
    if (!body) {
      return ".";
    }
    try {
      const payload = JSON.parse(body);
      const parts = [];
      if (payload.finishedAt) {
        parts.push(`finished ${payload.finishedAt}`);
      }
      if (payload.startedAt && !payload.finishedAt) {
        parts.push(`started ${payload.startedAt}`);
      }
      if (payload.status) {
        parts.push(`status ${payload.status}`);
      }
      if (payload.staleBefore !== undefined || payload.staleAfter !== undefined) {
        parts.push(`stale ${payload.staleBefore ?? "?"}->${payload.staleAfter ?? "?"}`);
      }
      if (payload.coverageEnd) {
        parts.push(`coverage through ${payload.coverageEnd}`);
      }
      if (payload.scheduled) {
        parts.push("scheduled");
      }
      return parts.length ? ` (${parts.join(", ")}).` : ".";
    } catch (error) {
      const summary = body.trim().replace(/\s+/g, " ").slice(0, 160);
      return summary ? `: ${summary}` : ".";
    }
  }
}

module.exports.normalizeConfiguredActions = normalizeConfiguredActions;
module.exports.shouldSuppressStartupReplay = shouldSuppressStartupReplay;
module.exports.DEFAULT_STARTUP_REPLAY_PROTECTION_MS = DEFAULT_STARTUP_REPLAY_PROTECTION_MS;

module.exports.homeKitName = homeKitName;
