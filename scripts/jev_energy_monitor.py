"""Scheduled, budgeted Jev energy advice and conservative low-energy delivery."""
import argparse
import fcntl
import json
import math
from functools import partial
from datetime import datetime, timezone
from pathlib import Path

import energy_low as low
from additional_announcements import load, save, stamp, daytime
from announcement_pause import active
from jev_laundry_review import JevBudgetUnavailable, call_jev

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = Path.home()/'Library/Application Support/SmartHomeMonitor'


def fresh(value, now, seconds=180):
    return 0 <= now-stamp(value) <= seconds


def sense_ev_observation(sense, valid_power):
    devices = sense.get('devices')
    if not valid_power or not isinstance(devices, list) or not all(isinstance(d, dict) for d in devices):
        return None
    readings = [d.get('watts') for d in devices if d.get('id') == 'category-ev']
    if readings:
        if len(readings) == 1 and low.number(readings[0]):
            return readings[0] >= 500
        return None
    # A reconciled live breakdown describes what Sense detected. "Other" can
    # still contain charging, so keep this cohort distinct from measured off.
    if sense.get('type') != 'realtime_update' or not sense.get('sampleAt'):
        return None
    loads = [d for d in devices if d.get('id') != 'solar']
    ids = [d.get('id') for d in loads]
    if ('unknown' not in ids or not all(isinstance(i, str) and i for i in ids)
            or len(ids) != len(set(ids)) or not all(low.number(d.get('watts')) for d in loads)):
        return None
    total = sense['watts']
    if abs(sum(d['watts'] for d in loads) - total) <= max(1, total * .01):
        return 'not_detected'
    return None


def sample_from(data, now):
    sense = load(data/'sense_now_latest.json')
    presence = load(data/'display_awake_presence_state.json')
    snapshot = load(data/'latest.json')
    virtual = load(data/'latest_homekit_virtual_sensors.json')
    measured_at = sense.get('sampleAt') if 'sampleAt' in sense else sense.get('capturedAt')
    watts = sense.get('watts')
    valid_power = (sense.get('ok') is True and sense.get('online') is True
                   and fresh(measured_at, now) and low.number(watts))
    home = presence.get('homePresent')
    seen = presence.get('lastConfirmedAt')
    if type(home) is not bool or not low.number(seen) or not 0 <= now-seen <= 90:
        home = None
    live_presence = load(data/'latest_display_awake.json')
    network = live_presence.get('unifi', {})
    current_home = live_presence.get('presence', {}).get('homePresent')
    if (live_presence.get('ok') is True and live_presence.get('mappingConfigured') is True
            and fresh(live_presence.get('generatedAt'),now,90)
            and network.get('ok') is True and network.get('cached') is False
            and type(current_home) is bool):
        home = current_home
    hvac, ev = None, None
    alarm = load(data/'latest_alarm_com.json')
    alarm_state = alarm.get('alarmState', {})
    if fresh(alarm.get('generatedAt'), now) and alarm_state.get('ok') is True:
        thermostats = [t for s in alarm_state.get('systems', [])
                       for t in s.get('components', {}).get('thermostats', [])]
        states = [str(t.get('stateText', '')).lower() for t in thermostats]
        if states and all(s in ('cooling','heating','off','idle') for s in states) and not any(t.get('isMalfunctioning') for t in thermostats):
            hvac = any(s in ('cooling','heating') for s in states)
    # Context values are HomeKit observations, not invented defaults for absent devices.
    if (hvac is None and fresh(snapshot.get('captured_at'), now)
            and fresh(virtual.get('generatedAt'), now)
            and fresh(virtual.get('freshness', {}).get('alarmPortalGeneratedAt'), now)):
        values = snapshot.get('homeEvents', {}).get('currentCharacteristics', {}).values()
        thermostat = [v.get('value') for v in values if v.get('plugin') == 'homebridge-node-alarm-dot-com'
                      and v.get('characteristic') == 'CurrentHeatingCoolingState']
        if thermostat and all(type(v) is int and v in (0,1,2) for v in thermostat):
            hvac = any(v != 0 for v in thermostat)
    ev = sense_ev_observation(sense, valid_power)
    return {'at': measured_at, 'source': 'sense_whole_house',
            'load_kw': watts/1000 if valid_power else None,
            'verified': valid_power, 'home': home, 'hvac': hvac, 'ev': ev}


def review_request(sample, usual):
    return {'model': 'jev-1.14.0', 'state': {
        'whole_house_kw': sample['load_kw'], 'matching_history_kw': usual,
        'someone_home': sample['home'], 'hvac_running': sample['hvac'], 'sense_ev_observation': sample['ev']},
        'questions': {'energy_review': {'type': 'choice',
            'instructions': 'Review energy evidence. Null is unknown. Do not infer appliance faults or causes. Missing context or baseline requires insufficient_data. This is advisory; never authorizes announcements.',
            'criteria': {'unusual_low': 'Complete matching context and load is less than half baseline.',
                         'unusual_high': 'Complete matching context and load is more than twice baseline.',
                         'typical': 'Complete context and load is within half to twice baseline.',
                         'insufficient_data': 'Any context or baseline is unknown.'}}}}


def review_allowed(sample, usual):
    if (sample.get('verified') is not True or low.context(sample) is None
            or not low.number(sample.get('load_kw')) or not low.number(usual) or usual <= 0):
        return {'insufficient_data'}
    if sample['load_kw'] < usual * .5:
        return {'unusual_low'}
    if sample['load_kw'] > usual * 2:
        return {'unusual_high'}
    return {'typical'}


def tick(data, config, now, *, mutate=False, ask=None, deliver=None):
    if ask is None:
        ask = partial(call_jev, scheduled=True)
    # Serialize scheduled and interactive advice: both publish the same cache/attempt files.
    if not mutate:
        return _tick(data, config, now, mutate=False, ask=ask, deliver=deliver)
    with (data/'jev_house.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status':'busy','reviewStatus':'busy','calls':0}
        return _tick(data, config, now, mutate=True, ask=ask, deliver=deliver)


def _tick(data, config, now, *, mutate, ask, deliver):
    sample = sample_from(data, now)
    path = data/'jev_energy_state.json'
    state = load(path)
    history = state.get('history', [])
    history = [r for r in history if 0 <= now-stamp(r.get('at')) <= 22*86400]
    prior = state.get('detector', {})
    if config.get('enabled') is not True:
        return {'status': 'disabled', 'calls': 0}
    import jev_house_advisor as advisor
    evidence = advisor.facts(data, now, sample=sample)
    if mutate:
        # Every pass records fresh conflicts even when the API is on cooldown.
        # This is a diagnostic record, not a completion or delivery decision.
        save(data/'latest_jev_house_diagnostics.json', {
            'generatedAt':datetime.fromtimestamp(now,timezone.utc).isoformat(),
            'laundryConflicts':evidence['laundry_conflicts'],
            'acceptedAdvice':advisor.cached(data,evidence,now),
            'audioExecuted':False})
    now_text = datetime.fromtimestamp(now, timezone.utc).isoformat()
    detector, decision = low.evaluate(sample, history, prior, now_text, enabled=True)
    if sample['verified'] and low.context(sample) is not None:
        if not history or history[-1]['at'] != sample['at']:
            history.append(sample)
    state.update(history=history, detector=detector)
    report = {'generatedAt': now_text, 'status': decision['status'], 'calls': 0,
              'historySamples': len(history), 'contextKnown': low.context(sample) is not None,
              'freshPower': sample['verified'], 'delivery': None}
    report['lowEnergyStatus'] = decision['status']
    report['missingContext'] = [key for key in ('home','hvac','ev') if not (low.valid_ev(sample.get(key)) if key == 'ev' else type(sample.get(key)) is bool)]
    report['senseEvObservation'] = sample.get('ev')
    # A single owner lock surrounds this function. Persist attempts before network.
    last_call = state.get('lastCall', 0)
    # Increase useful coverage without minute-by-minute model polling. The
    # shared monthly budget still applies to every scheduled/on-demand call.
    interval = config.get('review_interval_seconds', 43200)
    if type(interval) not in (int, float) or not math.isfinite(interval):
        interval = 43200
    interval = max(21600, min(86400, interval))
    review_due = now-last_call >= interval
    from zoneinfo import ZoneInfo
    local = datetime.fromtimestamp(now,ZoneInfo('America/Los_Angeles'))
    # One evening review can share the existing daily allocation, rather than
    # repeatedly polling Jev. Unknown EV context still blocks low-use alerts.
    evening_due = (config.get('evening_recap_enabled') and local.hour==19
        and state.get('eveningReviewDay')!=local.date().isoformat() and now-last_call>=300)
    review_due = review_due or evening_due
    candidate_due = decision['status'] == 'needs_jev' and now-last_call >= 21600
    report['reviewStatus'] = ('dry_run' if not mutate else 'stale_power' if not sample['verified']
        else 'quiet_hours' if not daytime(now) else 'due' if review_due or candidate_due else 'cooldown')
    last_attempt = load(data/'jev_house_attempt.json').get('at',0)
    shared_ready = low.number(last_attempt) and now-last_attempt >= 300
    if not shared_ready and report['reviewStatus']=='due': report['reviewStatus']='cooldown'
    if mutate and shared_ready and sample['verified'] and daytime(now) and (review_due or candidate_due):
        state['lastCall'] = now
        if evening_due: state['eveningReviewDay'] = local.date().isoformat()
        save(path, state)
        report['callAttempted'] = True
        is_candidate = candidate_due
        usual = low.baseline(sample, history, low.timestamp(now_text))
        request = decision['request'] if is_candidate else review_request(sample, usual)
        try:
            if not is_candidate:
                batch = advisor.request(evidence)
                batch['state'] = {**batch['state'], **request['state']}
                batch['questions'].update(request['questions'])
                request = batch
                save(data/'jev_house_attempt.json', {'at':now})
            response = ask(request)
            report['calls'] = 1
            report['reviewStatus'] = 'completed'
            report['model'] = response.get('model')
            report['usage'] = response.get('usage')
            if is_candidate:
                checked = datetime.now(timezone.utc).timestamp()
                current = sample_from(data, checked)
                # Any context/load change while the API was running cancels delivery.
                if current != sample or not fresh(sample['at'], checked):
                    report['status'] = 'changed_during_request'
                else:
                    detector, result = low.evaluate(sample, history, detector,
                        datetime.fromtimestamp(checked, timezone.utc).isoformat(), enabled=True,
                        reply={'request_hash': decision['request_hash'], 'response': response})
                    state['detector'] = detector
                    save(path, state)
                    report['status'] = result['status']
                    if result['status'] == 'eligible' and not active('energy_low') and deliver:
                        report['delivery'] = deliver(result['message'], 'energy_low').get('status')
            else:
                advisor.remember(data, evidence, response, now)
                choice = advisor.validated_choice(response, 'energy_review',
                    request['questions']['energy_review']['criteria'], review_allowed(sample, usual))
                if choice is None:
                    raise ValueError('Invalid or unsupported advisory answer')
                report['advisory'] = choice
                state['lastAdvisory'] = {'at': now_text, 'choice': choice}
        except JevBudgetUnavailable as error:
            report['reviewStatus'] = error.status
        except Exception as error:
            # Never print potentially credential-bearing request/exception details.
            report['status'] = 'jev_unavailable'
            report['errorType'] = type(error).__name__
            report['reviewStatus'] = 'unavailable'
    if mutate:
        from jev_house_features import scheduled
        # Re-read after the model call; never dispatch from changed/stale facts.
        checked = datetime.now(timezone.utc).timestamp()
        current_evidence = advisor.facts(data, checked) if config.get('evening_recap_enabled') and local.hour==19 else evidence
        report['eveningRecap'] = scheduled(data,current_evidence,
            advisor.cached(data,current_evidence,checked),now,config,deliver)
        save(path, state)
        save(data/'latest_jev_energy.json', report)
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--deliver', action='store_true')
    args = parser.parse_args()
    if args.deliver and ROOT != RUNTIME.resolve():
        raise RuntimeError('Requires deployed runtime')
    data = ROOT/'data'
    with (data/'jev_energy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        from generate_alerts import run_indoor_homepod_announcement
        report = tick(data, load(ROOT/'config/jev_energy.json'), datetime.now(timezone.utc).timestamp(),
                      mutate=args.deliver, deliver=run_indoor_homepod_announcement)
        print(json.dumps(report))


if __name__ == '__main__': main()
