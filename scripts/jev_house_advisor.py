"""Bounded household decision support. No mailbox access, audio, or device controls.

Only fixed categories, counts, and measurements leave this module. Model choices
must pass both response validation and local evidence gates before use.
"""
import argparse
import fcntl
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from additional_announcements import load, save, stamp, daytime
from energy_low import number
from jev_laundry_review import JevBudgetUnavailable, call_jev

MODEL = 'jev-1.14.0'
ROOT = Path(__file__).resolve().parents[1]
RUNTIME = Path.home()/'Library/Application Support/SmartHomeMonitor'
CATEGORIES = {
    'hvac': {'central ac', 'air conditioner', 'heat pump', 'furnace'},
    'ev': {'electric vehicle', 'ev charger', 'car charger'},
    'laundry': {'washer', 'dryer', 'washing machine', 'clothes dryer'},
}
LABELS = {'hvac':'heating or cooling', 'ev':'EV charging', 'laundry':'laundry'}
OPTIONS = {
    'contributor': {'hvac':'Measured HVAC contributor', 'ev':'Measured EV contributor',
        'laundry':'Measured laundry contributor', 'multiple':'Multiple measured contributors', 'unknown':'No supported explanation'},
    'attention': {'temperature':'Abnormal temperature', 'laundry':'Conflicting laundry readings',
        'detergent':'Freshly observed low detergent tank',
        'openings':'Open or unlocked entry', 'energy':'High consumption', 'services':'Verified service faults', 'none':'No verified issue'},
    'laundry': {'conflict':'Positive countdown conflicts with idle cycle flag', 'unknown':'No verified conflict'},
    'routine': {'announce':'A routine issue merits attention', 'combine':'Combine multiple routine issues',
        'quiet':'No additional routine summary needed'},
    'detail': {'energy':'Measured energy details', 'laundry':'Laundry evidence',
        'openings':'Reporting opening counts', 'unknown':'No supporting detail'},
    'savings': {'cooling_open':'Cooling with an opening', 'away_high':'Owner carried device away and unusually high matching load',
        'unknown':'No verified opportunity'},
}
from service_health import FAULT_LABELS, CHECKS
OPTIONS['service'] = {**{k:CHECKS[k] for k in CHECKS}, 'unknown':'No verified service fault'}
OPTIONS['maintenance'] = {'security':'Review reported security device trouble',
                          'detergent':'Refill freshly observed low detergent', 'unknown':'No verified maintenance need'}
from jev_house_features import OPTIONS as FEATURE_OPTIONS
OPTIONS.update(FEATURE_OPTIONS)


def fresh(value, now, seconds=180):
    return 0 <= now-stamp(value) <= seconds


def facts(data, now, sample=None):
    """Extract fresh facts without sending names, IDs, locations, or timestamps."""
    from jev_energy_monitor import sample_from
    import energy_low
    import generate_alerts
    sample = sample_from(data, now) if sample is None else sample
    context = load(data/'latest_energy_high_context.json')
    energy_known = (fresh(context.get('generatedAt'), now) and fresh(context.get('sampleAt'), now)
                    and number(context.get('liveLoadKw')) and number(context.get('thresholdKw'))
                    and context['thresholdKw'] > 0)
    load_kw = context['liveLoadKw'] if energy_known else None
    measured = {key:0. for key in CATEGORIES}
    for source in context.get('candidates', []) if energy_known else []:
        if source.get('source') != 'Sense' or not fresh(source.get('capturedAt'), now):
            continue
        seen = set()
        for device in source.get('devices', []):
            name = str(device.get('name', '')).strip().lower()
            identity = str(device.get('id') or name)
            watts = device.get('watts')
            if identity in seen or not number(watts) or watts < 200 or identity == 'solar':
                continue
            seen.add(identity)
            for category, names in CATEGORIES.items():
                if name in names or (category == 'ev' and identity == 'category-ev'):
                    measured[category] += watts/1000
    # Contradictory/overlapping estimates are not a supported attribution.
    if load_kw is None or sum(measured.values()) > load_kw*1.1:
        measured = {key:0. for key in CATEGORIES}
    alarm = load(data/'latest_alarm_com.json')
    observed = generate_alerts.household_observations(alarm,
        datetime.fromtimestamp(now, timezone.utc).isoformat(), max_age=3)
    openings = sum(v['state'] in ('open','unlocked') for k,v in observed.items()
                   if k.startswith(('sensors:','garages:','locks:')))
    reporting = sum(k.startswith(('sensors:','garages:','locks:')) for k in observed)
    hot = any(k.startswith('temperature:hot:') and v['state']=='open' for k,v in observed.items())
    cold = any(k.startswith('temperature:cold:') and v['state']=='open' for k,v in observed.items())
    cooling_open = any(k.startswith('cooling:') and v['state']=='open' for k,v in observed.items())
    laundry = load(data/'latest_smarthq_laundry_state.json')
    conflicts, remaining, tank_low = 0, [], None
    if laundry.get('ok') is True and fresh(laundry.get('capturedAt'),now):
        for name, device in laundry.get('devices',{}).items():
            if name not in ('washer','dryer','combo') or not fresh(device.get('apiLastSuccessAt'),now):
                continue
            if (name == 'washer' and fresh(device.get('detergentTankObservedAt'), now)
                    and type(device.get('detergentTankLow')) is bool):
                tank_low = device['detergentTankLow']
                from home_operations import condition
                if tank_low is True and condition(data,'detergent_tank_low',now) is False:
                    tank_low = None  # User resolved an older cloud episode; do not claim a new full reading.
            # A venting timer is not a wash countdown or an idle contradiction.
            if device.get('ventingActive') is True:
                continue
            seconds = device.get('remainingSeconds')
            if number(seconds) and 0 < seconds <= 86400:
                remaining.append(round(seconds/60,1))
                if device.get('inUse') is False:
                    conflicts += 1
    history = load(data/'jev_energy_state.json').get('history', [])
    usual = energy_low.baseline(sample, history, datetime.fromtimestamp(now,timezone.utc)) if sample['verified'] and energy_low.context(sample) is not None else None
    evidence = {'load_kw':load_kw, 'threshold_kw':context['thresholdKw'] if energy_known else None,
        'high':load_kw >= context['thresholdKw'] if energy_known else None,
        'measured_kw':{k:round(v,3) for k,v in measured.items()},
        'openings':openings, 'reporting_openings':reporting, 'hot':hot, 'cold':cold,
        'cooling_open':cooling_open, 'laundry_conflicts':conflicts, 'remaining_minutes':remaining[:3],
        'owner_home':sample['home'], 'usual_kw':usual,
        'away_high':sample['home'] is False and usual is not None and sample['load_kw'] > 2*usual,
        'daytime':daytime(now), 'detergent_low':tank_low}
    from service_health import build, evidence as service_evidence
    evidence.update(service_evidence(build(data,now)))
    from jev_house_features import enrich
    return enrich(data,evidence,now)


QUESTION_INSTRUCTIONS = {
    'attention':'Rank the most urgent verified issue. Prioritize temperature and conflicting laundry, then entries/security, then optimization. Never omit other issues.',
    'service':'Choose the next verified service check: Homebridge outage, laundry telemetry, reported security trouble, meter reliability, utility coverage, then permissions. Unknown if none.',
    'maintenance':'Choose a verified maintenance need: review reported security trouble before detergent refill. Never infer a device fault or treat missing readings as healthy.',
    'timing':'Prefer measured sustained solar surplus. Otherwise only conditional historical-plan tariff guidance is allowed when tariff_hint_available is true. Never claim current prices or cheapest total cost.',
}


def request(evidence):
    return {'model':MODEL, 'state':evidence, 'questions':{
        key:{'type':'choice', 'criteria':choices,
             'instructions':QUESTION_INSTRUCTIONS.get(key,'Use verified evidence only; null is unknown. Never infer completion, faults, or permission to mute alerts.')}
        for key,choices in OPTIONS.items()}}


def digest(evidence):
    return hashlib.sha256(json.dumps(evidence,sort_keys=True,allow_nan=False).encode()).hexdigest()


def supported(e):
    contributors = {k for k,v in e['measured_kw'].items() if v>=.2} if e['high'] is True else set()
    if len(contributors)>1:
        contributors.add('multiple')
    attention = set()
    if e['hot'] or e['cold']: attention.add('temperature')
    if e['laundry_conflicts']: attention.add('laundry')
    if e.get('detergent_low') is True: attention.add('detergent')
    if e['openings']: attention.add('openings')
    if e['high'] is True: attention.add('energy')
    service_faults = {k for k,v in e.get('service_faults',{}).items() if k in CHECKS and v is True}
    if service_faults: attention.add('services')
    maintenance = {'unknown'}
    if e.get('detergent_low') is True: maintenance.add('detergent')
    if e.get('security_trouble_count') is not None and e['security_trouble_count'] > 0: maintenance.add('security')
    details = ({'energy'} if e['load_kw'] is not None else set())
    if e['remaining_minutes']: details.add('laundry')
    if e['reporting_openings']: details.add('openings')
    savings = {'unknown'}
    if e['cooling_open']: savings.add('cooling_open')
    if e['away_high']: savings.add('away_high')
    routine = {'quiet'}
    if e['daytime'] and attention: routine.add('announce')
    if e['daytime'] and len(attention)>1: routine.add('combine')
    from jev_house_features import supported as feature_supported
    return {**feature_supported(e), 'contributor':contributors|{'unknown'}, 'attention':attention|{'none'},
        'laundry':{'unknown','conflict'} if e['laundry_conflicts'] else {'unknown'},
        'routine':routine, 'detail':details|{'unknown'}, 'savings':savings,
        'service':service_faults|{'unknown'}, 'maintenance':maintenance}


def validated_choice(response, key, options, allowed):
    """Validate the complete Choice contract and independent local evidence."""
    try:
        if response.get('model') != MODEL:
            return None
        answer = response['answers'][key]
        probabilities = answer['probabilities']
        choice = answer['choice']
        confidence = answer['confidence']
        if (answer['type'] == 'choice' and choice in allowed
                and isinstance(probabilities, dict) and set(probabilities) == set(options)
                and all(number(v) and v <= 1 for v in probabilities.values())
                and abs(sum(probabilities.values()) - 1) < .001
                and number(confidence) and .9 <= confidence <= 1
                and probabilities[choice] >= .9
                and probabilities[choice] == max(probabilities.values())):
            return choice
    except (KeyError, TypeError, AttributeError):
        pass
    return None


def validated(response, evidence):
    """Each answer fails independently. Probabilities do not override evidence."""
    allowed = supported(evidence)
    results = {}
    for key, options in OPTIONS.items():
        choice = validated_choice(response, key, options, allowed[key])
        if choice is not None:
            results[key] = choice
    return results


def remember(data, evidence, response, now):
    if response.get('model') != MODEL:
        raise ValueError('Unexpected JEV model')
    report = {'at':now, 'hash':digest(evidence), 'choices':validated(response,evidence),
              'model':MODEL, 'usage':response.get('usage'), 'audioExecuted':False}
    save(data/'jev_house_advice.json',report)
    return report


def cached(data, evidence, now):
    report = load(data/'jev_house_advice.json')
    at = report.get('at')
    if report.get('model') != MODEL or not number(at) or not 0<=now-at<=600 or report.get('hash')!=digest(evidence):
        return {}
    # Reapply local gates even to persisted model choices.
    allowed = supported(evidence)
    return {k:v for k,v in report.get('choices',{}).items() if k in allowed and v in allowed[k]}


def refresh(data, now, *, ask=call_jev, interval=300):
    """Persist attempt before API; unknown/failure always uses local fallback."""
    with (data/'jev_house.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status':'busy','calls':0}
        e = facts(data,now)
        if cached(data,e,now):
            return {'status':'cached','calls':0}
        state = load(data/'jev_house_attempt.json')
        last = state.get('at',0)
        if not number(last) or now-last<interval:
            return {'status':'cooldown','calls':0}
        save(data/'jev_house_attempt.json',{'at':now})
        try:
            response = ask(request(e))
            result = remember(data,e,response,now)
            return {'status':'reviewed','calls':1,'accepted':result['choices'],'usage':result['usage']}
        except JevBudgetUnavailable as error:
            return {'status':error.status,'calls':0}
        except Exception as error:
            return {'status':'unavailable','calls':0,'errorType':type(error).__name__}


def energy_text(e, choices):
    if e['load_kw'] is None: return 'Current energy readings are unavailable.'
    if not e['high']: return 'Energy use is normal.'
    key = choices.get('contributor')
    keys = [k for k,v in e['measured_kw'].items() if v>=.2] if key=='multiple' else [key]
    details = [f"{LABELS[k]}, about {e['measured_kw'][k]:.1f} kilowatts" for k in keys
               if k in LABELS and e['measured_kw'][k]>=.2]
    if not details: return 'Energy is high; no verified appliance explanation is available.'
    return 'Energy is high. Sense estimates '+ '; '.join(details)+'. These are contributors, not proof of the full cause.'


def attention_text(e, choices):
    issues = {}
    if e['hot'] or e['cold']: issues['temperature']='Indoor temperature is unusually '+('hot' if e['hot'] else 'cold')+'.'
    if e['laundry_conflicts']: issues['laundry']='Laundry reports time remaining despite an idle flag. Completion is not confirmed.'
    if e.get('detergent_low') is True: issues['detergent']='The washer detergent tank is low. Refill the SmartDispense tank.'
    if e['openings']: issues['openings']=f"{e['openings']} reporting doors, windows, garages, or locks are open or unlocked."
    if e['high']: issues['energy']='Energy use is high.'
    fault_keys = [key for key in FAULT_LABELS if e.get('service_faults', {}).get(key) is True]
    service_order = ('homebridge', 'alarm', 'laundry', 'relay', 'garage', 'meters', 'sce', 'permissions')
    ordered_faults = [key for key in service_order if key in fault_keys]
    ordered_faults.extend(key for key in fault_keys if key not in ordered_faults)
    service_choice = choices.get('service')
    if service_choice in ordered_faults:
        ordered_faults.remove(service_choice)
        ordered_faults.insert(0, service_choice)

    order = ('temperature', 'openings', 'laundry', choices.get('attention'), 'services', 'detergent', 'energy')
    ordered = []
    for key in dict.fromkeys(order):
        if key == 'services':
            ordered.extend((FAULT_LABELS[fault], CHECKS.get(fault)) for fault in ordered_faults)
        elif key in issues:
            ordered.append((issues[key], None))

    if ordered:
        first, next_check = ordered[0]
        result = ['First priority: ' + first]
        if next_check:
            result.append(next_check)
        if len(ordered) > 1:
            result.append('Also: ' + ' '.join(issue for issue, _ in ordered[1:]))
    else:
        result = ['No issues identified in the available readings.']
    if not e['reporting_openings'] or e['load_kw'] is None:
        result.append('Some sensor readings are unavailable; this is not an all-clear.')
    return ' '.join(result)


def reviewed_attention(data, now):
    """Record the model evidence used for this reply without retaining household text."""
    try:
        review = refresh(data, now)
    except (ValueError, OSError, TypeError):
        review = {'status': 'unavailable'}
    current = facts(data, now)
    choices = cached(data, current, now)
    reply = attention_text(current, choices)
    count = current.get('security_trouble_count')
    if choices.get('maintenance') == 'security' and type(count) is int and count > 0:
        reply += f" Alarm.com lists {count} trouble conditions for review."
    receipt = {'at': now, 'review': review['status'], 'model': MODEL if choices else None,
               'choices': {k: choices[k] for k in ('attention','service','maintenance') if k in choices},
               'replySha256': hashlib.sha256(reply.encode()).hexdigest()}
    # Concurrent requests append separate short records.
    try:
        with (data/'siri_attention_receipts.jsonl').open('a') as stream:
            stream.write(json.dumps(receipt) + '\n')
    except OSError:
        pass
    return reply


def savings_text(e, choices):
    choice = choices.get('savings')
    if choice=='cooling_open' and e['cooling_open']:
        return 'Cooling is running with a reporting door or window open. Closing it may reduce energy use.'
    if choice=='away_high' and e['away_high']:
        return 'Your carried device is not reporting home and consumption is unusually high for matching conditions. Others may still be home; check what is running. Nothing was switched off.'
    fault = e.get('service_faults',{})
    limitations = []
    if fault.get('sce') is True: limitations.append('Utility intervals are stale; cost estimates and cheapest-time advice need current coverage and verified rates.')
    if fault.get('meters') is True: limitations.append(FAULT_LABELS['meters'])
    return 'No energy-saving opportunity is verified in the current readings.' + (' ' + ' '.join(limitations) if limitations else '')


def render(mode, data, now):
    e = facts(data,now)
    c = cached(data,e,now)
    if mode in ('changes','wait','laundrytime','unusual','recap'):
        from jev_house_features import render as feature_render
        return feature_render(mode,e,c)
    if mode=='energy': return energy_text(e,c)
    if mode in ('attention','complications'): return attention_text(e,c)
    if mode=='savings': return savings_text(e,c)
    if mode=='diagnostics':
        fault = c.get('service')
        next_check = (' '+CHECKS[fault]) if fault in CHECKS and e.get('service_faults',{}).get(fault) is True else ''
        return (('Laundry telemetry conflicts: time remains despite an idle flag. The completion detector still requires its own verified finish evidence.'
                + (' The model review also flags this conflict.' if c.get('laundry')=='conflict' else '')
                if e['laundry_conflicts'] else 'No fresh laundry telemetry conflict is identified. This does not confirm completion or announcement delivery.') + next_check)
    if mode=='routine':
        return {'announce':'A verified routine issue merits attention.',
            'combine':'Several routine issues could be combined into one report.',
            'quiet':'No additional routine summary is recommended.'}.get(c.get('routine'),'No confident routine-summary recommendation is available.')+' This is advice only; safety and laundry alerts are unchanged.'
    if mode=='energy_detail':
        if e['load_kw'] is None: return 'Current energy details are unavailable.'
        return f"House load is {e['load_kw']:.1f} kilowatts; the threshold is {e['threshold_kw']:.1f}. "+energy_text(e,c)
    if mode=='detail':
        service = c.get('service')
        if service in CHECKS and e.get('service_faults',{}).get(service) is True:
            return FAULT_LABELS[service]+' '+CHECKS[service]
        if c.get('maintenance')=='detergent' and e.get('detergent_low') is True:
            return 'The washer detergent tank is low. Refill the SmartDispense tank.'
        if c.get('maintenance')=='security' and e.get('security_trouble_count',0):
            return f"Alarm.com reports {e['security_trouble_count']} trouble conditions. Check its current device trouble report."
        choice=c.get('detail')
        if choice=='energy': return render('energy_detail',data,now)
        if choice=='laundry': return 'Reporting laundry countdowns: '+', '.join(f'{v:g} minutes' for v in e['remaining_minutes'])+'. Time remaining is not a finish signal.'
        if choice=='openings': return f"{e['openings']} of {e['reporting_openings']} reporting openings or locks are open or unlocked."
        return 'No additional verified detail is available.'
    raise ValueError('Unknown advisory mode')


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--review',action='store_true')
    parser.add_argument('--mode',choices=('energy','attention','savings','diagnostics','routine','detail'),default='attention')
    args=parser.parse_args()
    now=datetime.now(timezone.utc).timestamp()
    if args.review:
        if ROOT.resolve()!=RUNTIME.resolve(): raise SystemExit('Requires deployed runtime')
        print(json.dumps(refresh(ROOT/'data',now)))
    else:
        print(render(args.mode,ROOT/'data',now))


if __name__=='__main__': main()
