"""On-demand home briefings. No device changes or scheduled announcements."""
import argparse
import json
import math
import fcntl
from datetime import datetime, timezone
from pathlib import Path

import generate_alerts as alerts

MODES = ("status", "energy", "complications", "discharge", "night", "changes", "explain", "hold", "leave", "unusual", "departure", "quiet", "morning", "running", "openings", "resume", "washerfree", "more", "repeat", "snooze", "why", "acknowledge", "attention", "savings", "diagnostics", "routine")
BASELINE = alerts.DATA_DIR / "dr_house_baseline.json"
MODES += ("wait", "laundrytime", "recap")


def observations(now):
    items = alerts.household_observations(alerts.load_alarm_com(), now)
    values = {key: {"name": value["name"], "state": value["state"]} for key, value in items.items() if not key.startswith(("cooling:", "temperature:"))}
    energy = alerts.load_json_file(alerts.ENERGY_HIGH_CONTEXT_PATH) or {}
    if fresh(energy, "generatedAt", now) and fresh(energy, "sampleAt", now) and isinstance(energy.get("active"), bool):
        values["energy"] = {"name": "Energy High", "state": "active" if energy["active"] else "clear"}
    laundry = alerts.load_json_file(alerts.DATA_DIR / "latest_smarthq_laundry_state.json") or {}
    if laundry.get("ok") is True and fresh(laundry, "capturedAt", now):
        for key, device in (laundry.get("devices") or {}).items():
            if fresh(device, "apiLastSuccessAt", now, 300) and isinstance(device.get("cycleActive"), bool):
                values["laundry:" + key] = {"name": key, "state": "running" if device["cycleActive"] else "idle"}
    return values


def changes_message(previous, current, now):
    if not fresh(previous, "at", now, 86400):
        return "No recent rounds to compare against. This check establishes the baseline."
    old = previous.get("observations") or {}
    changes = [f"{v['name']} is now {v['state']}" for k, v in current.items() if k in old and old[k].get("state") != v["state"]]
    missing = set(old) - set(current)
    text = "Interval changes: " + "; ".join(changes[:6]) + "." if changes else "No significant changes in the comparable readings."
    if missing:
        text += " Some previous readings are unavailable; they are not assumed normal."
    return text


def explanation(now, energy):
    path = alerts.DATA_DIR / "homepod_announcement_events.jsonl"
    try:
        # Bounded tail; don't replay old or failed announcements.
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 262144))
            rows = handle.read().decode("utf-8", errors="replace").splitlines()
        for line in reversed(rows):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            identifier = str(event.get("announcementId", ""))
            if event.get("ok") is not True or event.get("skipped") or identifier.startswith("dr_house_"):
                continue
            if not fresh(event, "at", now, 7200):
                break
            if identifier.startswith("calendar-"):
                return "The last alert was an appointment reminder. " + (calendar_summary(now) or "I cannot repeat personal details without a current eligible appointment and verified home presence.")
            if identifier.startswith("energy_"):
                return energy_message(energy, now, True)
            if identifier in ("washer", "dryer", "combo", "bubbler_on", "household_reminder"):
                return "Last alert: " + str(event.get("message", ""))[:240] + " No additional trigger details were recorded."
            return "I cannot reliably explain the last alert from the recorded evidence."
    except OSError:
        pass
    return "There is no recent accepted announcement to explain."


def fresh(data, key, now, seconds=600):
    age = alerts.elapsed_minutes(data.get(key), now)
    return age is not None and 0 <= age * 60 <= seconds


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def more_message(now):
    """Expand the latest accepted house reply; never rerun a state-changing command."""
    try:
        with (alerts.DATA_DIR / "homepod_announcement_events.jsonl").open("rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - 262144))
            rows = handle.read().decode("utf-8", errors="replace").splitlines()
        for line in reversed(rows):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("ok") is not True or event.get("skipped"):
                continue
            if not fresh(event, "at", now, 600):
                break
            identifier = str(event.get("announcementId", ""))
            if identifier.startswith('calendar-'):
                return 'That was a personal appointment reminder. Use Repeat that for an exact occurrence and home-presence check.'
            if identifier.startswith('energy_'):
                from jev_house_advisor import render
                return render('energy_detail', alerts.DATA_DIR, datetime.fromisoformat(now).timestamp())
            if identifier in ('washer', 'dryer', 'combo'):
                from jev_house_advisor import render
                return 'That was a laundry alert. Current check: '+render('diagnostics', alerts.DATA_DIR, datetime.fromisoformat(now).timestamp())
            if not identifier.startswith("dr_house_") or identifier == "dr_house_more":
                continue
            mode = identifier.removeprefix("dr_house_")
            if mode in ('attention','savings','diagnostics','routine','complications','wait','laundrytime','recap'):
                from jev_house_advisor import render
                return render('detail' if mode in ('attention','complications') else mode, alerts.DATA_DIR, datetime.fromisoformat(now).timestamp())
            if mode in ("energy", "running", "unusual"):
                from jev_house_advisor import render
                return render('energy_detail', alerts.DATA_DIR, datetime.fromisoformat(now).timestamp())
            if mode in ("hold", "quiet", "resume"):
                return "These controls affect routine announcements only. Safety alerts remain enabled. Resuming cancels the temporary pause, not ordinary quiet hours; missed alerts are not replayed."
            if mode == "washerfree":
                return "The reminder requires a fresh active wash cycle and uses its confirmed finish event, not a timer or power dip. It does not mean the washer has been unloaded. Quiet mode still applies."
            if mode == "departure":
                return (calendar_summary(now, departure_only=True) or "No current departure estimate is available for a verified person at home.") + " Timing uses driving directions and your configured arrival buffer."
            if mode in ("status", "morning", "discharge"):
                from jev_house_advisor import render
                return render('detail', alerts.DATA_DIR, datetime.fromisoformat(now).timestamp())
            if mode in ("openings", "leave", "night", "complications", "changes"):
                return build("leave") + " This is a fresh sensor check, not proof of complete coverage. Nothing was locked or armed."
            if mode == "explain":
                return explanation(now, alerts.load_json_file(alerts.ENERGY_HIGH_CONTEXT_PATH) or {})
            return "No additional details are available for that reply."
    except OSError:
        pass
    return "Ask a house question first, then say Tell me more within ten minutes."


def energy_message(context, now, explain=False):
    if not fresh(context, "generatedAt", now) or not fresh(context, "sampleAt", now):
        return "Energy readings are unavailable."
    load, threshold = context.get("liveLoadKw"), context.get("thresholdKw")
    if not number(load) or not number(threshold) or threshold <= 0:
        return "Current energy readings are unavailable."
    high = load >= threshold
    if not explain:
        return "Energy use is high." if high else "Energy use is within the current normal range."
    if not high:
        return "Energy use is normal."
    loads = []
    for candidate in context.get("candidates") or []:
        if candidate.get("source") != "Sense" or not fresh(candidate, "capturedAt", now):
            continue
        for device in candidate.get("devices") or []:
            name, watts = str(device.get("name") or ""), device.get("watts")
            if name.lower() not in ("solar", "other", "unknown", "always on") and str(device.get("id", "")).lower() != "solar" and number(watts) and watts >= 200:
                loads.append((watts, name))
    if loads:
        watts, name = max(loads)
        name = "AC" if name.lower() == "central ac" else name
        return f"Energy is high; {name} is using about {watts / 1000:.1f} kilowatts."
    return "Energy is high; cause unknown."


def status_message(alarm, laundry, energy, now, calendar_text="", weather_text=""):
    parts = ["House rounds."]
    observations = alerts.household_observations(alarm, now)
    openings = list(dict.fromkeys(v["name"] for k, v in observations.items() if not k.startswith(("cooling:", "temperature:")) and v["state"] in ("open", "unlocked")))
    if openings:
        parts.append("Needs attention. Open or unlocked: " + ", ".join(openings[:4]) + (f", and {len(openings)-4} more" if len(openings)>4 else "") + ".")
    if laundry.get("ok") is True and fresh(laundry, "capturedAt", now):
        for name, device in (laundry.get("devices") or {}).items():
            if not fresh(device, "apiLastSuccessAt", now, 300):
                continue
            label = {"washer": "The washer", "dryer": "The dryer", "combo": "The washer dryer combo"}.get(name, "A laundry appliance")
            if device.get("cycleActive") is True:
                remaining = device.get("remainingSeconds")
                parts.append(f"{label} has about {math.ceil(remaining / 60)} minutes remaining." if number(remaining) and 0 < remaining < 86400 else f"{label} is running.")
    parts.append(energy_message(energy, now))
    if calendar_text:
        parts.append(calendar_text)
    if weather_text:
        parts.append(weather_text)
    if not observations:
        parts.append("Door and lock status is unavailable.")
    return " ".join(parts)


def calendar_summary(now, departure_only=False):
    # Query the authorized helper and actual phones; never use a tablet as presence.
    import calendar_announcements as cal
    try:
        config = json.loads(cal.CONFIG.read_text())
        snapshot = cal.invoke()
        if not fresh(snapshot, "generatedAt", now, 90):
            return ""
        current = datetime.now(timezone.utc).timestamp()
        clients = cal.active_clients()
        events = []
        for event in snapshot.get("events", []):
            owner = event.get("calendar")
            mac = config.get("phones", {}).get(owner)
            if not mac or not cal.is_home(clients, mac, current) or event.get("allDay") or event.get("status") == 3:
                continue
            start = cal.timestamp(event["start"])
            if 0 < start - current <= 10800:
                events.append((start, event))
        if not events:
            return ""
        start, event = min(events, key=lambda item: item[0])
        owner = event["calendar"]
        departure_text = ""
        if cal.eligible(event, current) and config.get("homeAddress"):
            try:
                eta = cal.invoke("--eta", config["homeAddress"], str(event["latitude"]), str(event["longitude"]))
                seconds = eta.get("seconds")
                if fresh(eta, "generatedAt", datetime.now(timezone.utc).isoformat(), 90) and number(seconds) and 0 < seconds <= 10800:
                    leave_in = (start - datetime.now(timezone.utc).timestamp() - seconds) / 60 - config.get("arrivalBufferMinutes", 15)
                    departure_text = (" Leave now" if leave_in <= 0 else f" Leave in about {math.ceil(leave_in)} minutes") + f" for a {math.ceil(seconds / 60)} minute drive, including your arrival buffer."
            except Exception:
                pass
        if not cal.is_home(cal.active_clients(), config["phones"][owner], datetime.now(timezone.utc).timestamp()):
            return ""
        if departure_only:
            if cal.video_event(event, current):
                return f"{owner}, your next appointment is online; no drive needed."
            return f"{owner}," + departure_text if departure_text else "I cannot estimate departure without a mapped destination and current travel time."
        return f"{owner}, {str(event.get('title') or 'your appointment')[:100]} starts in about {max(1, math.ceil((start-current)/60))} minutes." + departure_text
    except Exception:
        return ""


def laundry_status_message(laundry, now):
    if laundry.get("ok") is not True or not fresh(laundry, "capturedAt", now, 300):
        return "Laundry readings are unavailable or stale. I cannot confirm the current cycle status."
    parts = []
    for key, label in (("washer", "The washer"), ("dryer", "The dryer"),
                       ("combo", "The washer dryer combo")):
        device = (laundry.get("devices") or {}).get(key, {})
        if not fresh(device, "apiLastSuccessAt", now, 300):
            parts.append(label + " status is unavailable or stale.")
        elif device.get("cycleActive") is True:
            text = label + " is running"
            remaining = device.get("remainingSeconds")
            if number(remaining) and remaining > 0:
                minutes = math.ceil(remaining / 60)
                text += f", with about {minutes} minute{'s' if minutes != 1 else ''} remaining"
            parts.append(text + ".")
        elif device.get("ventingActive") is True:
            parts.append(label + " is venting.")
        elif device.get("inUse") is True:
            parts.append(label + " reports in use; no active cycle is confirmed.")
        elif device.get("cycleActive") is False and device.get("inUse") is False:
            parts.append(label + " is not running.")
        else:
            parts.append(label + " cycle status is unavailable.")
    return " ".join(parts)


def build(mode):
    if mode == "acknowledge":
        return "Announcements acknowledged. Repeats stopped."
    if mode in ("repeat", "snooze", "why"):
        from announcement_followup import request
        return request(mode)
    now = datetime.now(timezone.utc).isoformat()
    if mode == "diagnostics":
        return laundry_status_message(
            alerts.load_json_file(alerts.DATA_DIR / "latest_smarthq_laundry_state.json") or {}, now)
    if mode in ('attention','savings','diagnostics','routine','changes','wait','laundrytime','unusual','recap'):
        from jev_house_advisor import render
        return render(mode, alerts.DATA_DIR, datetime.fromisoformat(now).timestamp())
    if mode == "more":
        return more_message(now)
    energy = alerts.load_json_file(alerts.ENERGY_HIGH_CONTEXT_PATH) or {}
    if mode == "resume":
        return "Routine announcements resumed."
    if mode == "washerfree":
        laundry = alerts.load_json_file(alerts.DATA_DIR / "latest_smarthq_laundry_state.json") or {}
        device = (laundry.get("devices") or {}).get("washer", {})
        if laundry.get("ok") is not True or not fresh(laundry, "capturedAt", now) or not fresh(device, "apiLastSuccessAt", now, 300):
            return "Washer status unavailable; no reminder set."
        if device.get("cycleActive") is not True:
            return "No active wash cycle reported; no reminder set."
        return "I’ll remind you when this wash cycle finishes."
    if mode == "openings":
        items = alerts.household_observations(alerts.load_alarm_com(), now)
        items = {k: v for k, v in items.items() if k.startswith(("sensors:", "garages:"))}
        if not items:
            return "Door, window and garage readings unavailable."
        names = list(dict.fromkeys(v["name"] for v in items.values() if v["state"] == "open"))
        return "Open: " + ", ".join(names) + "." if names else "No openings among reporting doors, windows and garages."
    if mode == "running":
        items = observations(now)
        names = [v["name"] for k, v in items.items() if k.startswith("laundry:") and v["state"] == "running"]
        if fresh(energy, "generatedAt", now) and fresh(energy, "sampleAt", now):
            loads = []
            for source in energy.get("candidates") or []:
                if source.get("source") == "Sense" and fresh(source, "capturedAt", now):
                    for device in source.get("devices") or []:
                        name, watts = str(device.get("name") or ""), device.get("watts")
                        if name and name.lower() not in ("solar", "other", "unknown", "always on") and str(device.get("id", "")).lower() != "solar" and number(watts) and watts >= 200:
                            loads.append((watts, name))
            names.extend(name for watts, name in sorted(loads, reverse=True)[:3])
        names = list(dict.fromkeys(n.lower() for n in names))
        return "Reported running: " + ", ".join(names) + "." if names else "No running appliances identified in available readings."
    if mode == "quiet":
        return "Routine announcements muted until 8 AM. Safety alerts stay on."
    if mode == "departure":
        return calendar_summary(now, departure_only=True) or "No departure estimate is available for a verified person at home."
    if mode == "leave":
        text = alerts.bedtime_message(alerts.load_alarm_com(), now).replace("Bedtime check.", "Departure check.")
        running = [v["name"] for k, v in observations(now).items() if k.startswith("laundry:") and v["state"] == "running"]
        return text + (" Running: " + ", ".join(running) + "." if running else "")
    if mode == "unusual":
        issues = []
        summary = energy_message(energy, now, explain=True)
        if summary != "Energy use is normal.":
            issues.append(summary)
        temperatures = alerts.household_observations(alerts.load_alarm_com(), now)
        issues.extend(f"Indoor temperature is unusually {k.split(':')[1]}." for k, v in temperatures.items() if k.startswith("temperature:") and v["state"] == "open")
        if not any(k.startswith("temperature:") for k in temperatures):
            issues.append("Temperature readings unavailable.")
        return " ".join(issues[:3]) or "Nothing unusual in the available energy and temperature readings."
    if mode == "morning":
        from household_weather import check, stamp
        current = datetime.now(timezone.utc).timestamp()
        forecast = check({}, {}, current)[0].get("forecast", {})
        weather = "Weather unavailable."
        try:
            if 0 <= current - stamp(forecast["updateTime"]) <= 21600:
                period = next(p for p in forecast["periods"] if stamp(p["startTime"]) <= current < stamp(p["endTime"]))
                weather = f"{period['shortForecast']}, {period['temperature']} degrees {period['temperatureUnit']}."
        except (KeyError, ValueError, TypeError, StopIteration):
            pass
        return " ".join(filter(None, ("Good morning.", weather, calendar_summary(now), build("complications"))))
    if mode == "hold":
        return "Routine announcements are on hold for one hour. Detector alarms are unchanged."
    if mode == "changes":
        return changes_message(alerts.load_json_file(BASELINE) or {}, observations(now), now)
    if mode == "explain":
        return explanation(now, energy)
    if mode == "complications":
        current = observations(now)
        problems = [f"{v['name']} is {v['state']}" for k, v in current.items() if v["state"] in ("open", "unlocked") or (k == "energy" and v["state"] == "active")]
        if not any(k.startswith(("sensors:", "garages:", "locks:")) for k in current):
            problems.append("door and lock readings are unavailable")
        if "energy" not in current:
            problems.append("energy readings are unavailable")
        return "Needs attention: " + "; ".join(problems[:6]) + "." if problems else ""
    if mode in ("discharge", "night"):
        text = alerts.bedtime_message(alerts.load_alarm_com(), now)
        if mode == "discharge":
            text = text.replace("Bedtime check.", "Departure summary.")
        running = [v["name"] for k, v in observations(now).items() if k.startswith("laundry:") and v["state"] == "running"]
        if running:
            text += " Laundry still running: " + ", ".join(running) + "."
        if mode == "discharge":
            text += " " + calendar_summary(now)
        return text
    if mode == "energy":
        return "" + energy_message(energy, now, explain=True)
    weather_text = ""
    try:
        from household_weather import check, rain_expected
        state, _ = check({}, {}, datetime.now(timezone.utc).timestamp())
        if rain_expected(state.get("forecast", {}), datetime.now(timezone.utc).timestamp()) is True:
            weather_text = "Rain is likely within the next hour."
    except Exception:
        pass
    return status_message(alerts.load_alarm_com(), alerts.load_json_file(alerts.DATA_DIR / "latest_smarthq_laundry_state.json") or {}, energy, now, calendar_summary(now), weather_text)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=MODES, default="status")
    parser.add_argument("--speak", action="store_true")
    parser.add_argument("--review", action="store_true", help="Refresh JEV before replying to an attention check")
    args = parser.parse_args()
    if args.review and (args.mode != "attention" or args.speak):
        parser.error("--review is only for direct attention replies")
    if (args.speak or args.review) and not alerts.running_from_runtime_root():
        raise SystemExit("Spoken briefings and JEV review require deployed runtime")
    # Clearing reminders must never wait for another briefing or speaker relay.
    if args.mode == "acknowledge" and args.speak:
        from announcement_ack import acknowledge
        count = acknowledge(alerts.DATA_DIR)
        print(json.dumps({"ok": True, "acknowledged": count,
                          "status": "acknowledged", "message": "Announcements acknowledged. Repeats stopped."}))
        return 0
    if args.review:
        from jev_house_advisor import reviewed_attention
        print(reviewed_attention(alerts.DATA_DIR, datetime.now(timezone.utc).timestamp()))
        return 0
    if args.speak:
        lock = (alerts.DATA_DIR / "dr_house.lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"status": "skipped", "reason": "A briefing is already running"}))
            return 0
        if args.mode == "hold":
            from announcement_pause import hold
            hold()
        if args.mode == "quiet":
            from announcement_pause import quiet_until_morning
            quiet_until_morning()
    if args.mode == "snooze" and args.speak:
        from announcement_followup import request
        message = request("snooze", mutate=True)
    else:
        if args.speak and args.mode in ('energy','complications','attention','savings','diagnostics','routine','more','status','changes','wait','laundrytime','unusual','recap'):
            import jev_house_advisor as advisor
            # Failure, exhausted budget, or cooldown must not prevent the reply.
            try:
                advisor.refresh(alerts.DATA_DIR, datetime.now(timezone.utc).timestamp())
            except (OSError, ValueError, TypeError):
                pass
        message = build(args.mode)
        if args.speak and args.mode in ('energy','complications'):
            message = advisor.render(args.mode, alerts.DATA_DIR, datetime.now(timezone.utc).timestamp())
    if args.speak and args.mode == "resume":
        from announcement_pause import resume
        resume()
    if args.speak and args.mode == "washerfree" and message == "I’ll remind you when this wash cycle finishes.":
        from washer_free_reminder import update
        update(arm=True)
    if args.speak:
        if not alerts.running_from_runtime_root():
            raise SystemExit("Spoken briefings require deployed runtime")
        if not message:
            print(json.dumps({"status": "skipped", "reason": "No complications in available readings"}))
            return 0
        delivery = alerts.run_indoor_homepod_announcement(message, "dr_house_" + args.mode)
        if delivery.get('status') == 'accepted' and args.mode in ('changes','status','recap'):
            import jev_house_advisor as advisor
            from jev_house_features import checkpoint
            at=datetime.now(timezone.utc).timestamp()
            checkpoint(alerts.DATA_DIR,advisor.facts(alerts.DATA_DIR,at),at)
        if delivery.get("status") == "accepted" and args.mode in ("status", "night", "discharge", "changes", "complications"):
            now = datetime.now(timezone.utc).isoformat()
            BASELINE.write_text(json.dumps({"at": now, "observations": observations(now)}))
        print(json.dumps(delivery))
        return 0 if delivery.get("status") == "accepted" else 1
    print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
