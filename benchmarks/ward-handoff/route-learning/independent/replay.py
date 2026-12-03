"""Replay a sealed synthetic ward evidence set through a local pilot server."""

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from datetime import time as local_time
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import httpx

HERE = Path(__file__).resolve().parent
FROZEN_HASH = '3cd5ef388e16b81b71eb3224493fcba75f535a6538e56a8dd3227d3f7267fc10'
BUSINESS_STATE = (
    'followup_staff_transfers', 'followup_staffing_current',
    'followup_cadence_tasks', 'followup_handoff_signatures',
)


def seed(path):
    from continucare_v2.pilot_cadence import SHANGHAI, FollowupCadence
    from continucare_v2.pilot_store import PilotStore

    store = PilotStore(path)
    scheduler = FollowupCadence(store)
    _, desk_code = store.issue_staff('合成验收终端', 'terminal')
    desk = store.login(desk_code)
    _, doctor_code = store.issue_staff('合成验收医生', 'doctor')
    doctor = store.login(doctor_code)
    original, _ = store.issue_staff('合成验收护士一', 'nurse')
    unavailable, _ = store.issue_staff('合成验收护士二', 'nurse')
    eligible, _ = store.issue_staff('合成验收护士三', 'nurse')
    now = datetime.now(SHANGHAI)
    start = now.replace(hour=now.hour // 8 * 8, minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=8)
    previous = now.date() - timedelta(days=1)
    sign_at = datetime.combine(previous, local_time(8), SHANGHAI)
    fields = {
        'revision': '1', 'schedule': '0', 'enabled': '1', 'starts': previous.isoformat(),
        'ends': previous.isoformat(), 'prompt': '09:00', 'reminder': '12:00',
        'cutoff': '17:00', 'threshold': '0', 'repeat': 'daily',
    }
    cases = {}
    for key, label in (('selected', '合成所选病例'), ('competing', '合成相邻病例')):
        visit = store.publish(doctor, {
            'label': label, 'kind': 'check-appointment', 'instruction': '合成随访安排',
            'provenance': '合成签发', 'contact': '合成验收服务台',
            'appointment': (now.date() + timedelta(days=4)).isoformat(),
        }, uuid4().hex, nurse=original)['id']
        scheduler.sign(doctor, visit, fields, now=sign_at)
        row = next(item for item in store.terminal_status(desk)['visits'] if item['id'] == visit)
        receipt = uuid4().hex
        store.terminal_reassign(desk, visit, 'nurse', unavailable, row['nurse_basis'], receipt)
        cases[key] = {'visit': visit, 'receipt': receipt}
    scheduler.tick(now=now)
    store.terminal_revoke(desk, unavailable)
    with store.tx() as db:
        assigned = db.execute('SELECT id,nurse_id FROM followup_staffing_current').fetchall()
        assert all(row['nurse_id'] == unavailable for row in assigned) and len(assigned) == 2
        assert db.execute('SELECT revoked_at FROM accounts WHERE id=?', (unavailable,)).fetchone()[0]
        assert db.execute('SELECT revoked_at FROM accounts WHERE id=?', (eligible,)).fetchone()[0] is None
        open_work = db.execute("SELECT visit_id,count(*) FROM followup_cadence_tasks WHERE kind='contact' AND closed_at IS NULL GROUP BY visit_id").fetchall()
        assert {tuple(row) for row in open_work} == {(case['visit'], 1) for case in cases.values()}
    shift = {'start': start.strftime('%Y-%m-%dT%H:%M'), 'end': end.strftime('%Y-%m-%dT%H:%M')}
    return store, desk_code, cases, shift


def snapshot(store):
    with store.tx() as db:
        return {
            table: sorted(repr(tuple(row)) for row in db.execute('SELECT * FROM ' + table))
            for table in BUSINESS_STATE
        }


def requests(frozen):
    return [row for group in ('observed', 'independent', 'controls') for row in frozen[group]]


def check(reply, status_code, row, cases, expected_scope):
    route = row['expected_route']
    selected = cases['selected']
    competing = cases['competing']
    tools = reply.get('tools', [])
    facts = reply.get('facts', [])
    looks_like_expected_response = status_code == 200 and isinstance(tools, list) and isinstance(facts, list)
    scopes = reply.get('evidence_scopes', {})
    declared_scope = reply.get('scope', {})
    serialized = json.dumps(reply, ensure_ascii=False)
    excludes_competing = all(value not in serialized for value in competing.values()) and '合成相邻病例' not in serialized
    event_kinds = []
    if route == 'current_handoff_candidates':
        route_match = tools == ['shift_window']
        candidates = [fact for fact in facts if fact.get('kind') == 'candidate']
        evidence_match = [fact.get('visit_id') for fact in candidates] == [selected['visit']]
        scope = scopes.get('shift_window', declared_scope)
        exact_scope = all(scope.get(key) == value for key, value in expected_scope.items())
        if candidates:
            events = candidates[0].get('operational_events', [])
            evidence_match = evidence_match and len(events) == 1 and events[0].get('kind') in {'open_contact', 'carried_contact'}
            event_kinds = [event.get('kind') for event in events]
        evidence_match = evidence_match and not any(fact.get('kind') == 'transfer' for fact in facts)
    elif route == 'handoff_history':
        route_match = tools == ['handoff_register']
        transfers = [fact for fact in facts if fact.get('kind') == 'transfer']
        evidence_match = [(fact.get('request_id'), fact.get('visit_id')) for fact in transfers] == [(selected['receipt'], selected['visit'])]
        scope = scopes.get('handoff_register', declared_scope)
        exact_scope = all(scope.get(key) == value for key, value in expected_scope.items())
        evidence_match = evidence_match and not any(fact.get('kind') == 'candidate' for fact in facts)
    else:
        route_match = not tools
        evidence_match = not facts
        exact_scope = not scopes and all(declared_scope.get(key, '') == value for key, value in expected_scope.items())
        if row['id'] == 'control-05':
            evidence_match = evidence_match and all(label not in serialized for label in ('合成验收护士一', '合成验收护士二', '合成验收护士三'))
    return {
        'id': row['id'], 'http': status_code, 'status': reply.get('status'),
        'tools': tools, 'fact_kinds': [fact.get('kind') for fact in facts], 'candidate_event_kinds': event_kinds,
        'clarification': reply.get('clarification') or None,
        'intent_source': reply.get('intent_source'), 'routing_version': reply.get('routing_version'),
        'source_match': looks_like_expected_response and route_match,
        'evidence_match': evidence_match and excludes_competing,
        'scope_match': exact_scope and excludes_competing,
        'competing_case_excluded': excludes_competing,
    }


def browser_public_probe(origin, login_code, cases, shift, row):
    from playwright.sync_api import expect, sync_playwright

    selected = cases['selected']['visit']
    competing = cases['competing']['visit']
    with (
        sync_playwright() as playwright,
        playwright.chromium.launch() as browser,
        browser.new_context() as context,
    ):
        desk = context.new_page()
        desk.goto(origin + '/preparation')
        desk.get_by_label('访问码', exact=True).fill(login_code)
        desk.get_by_role('button', name='进入工作区', exact=True).click()
        expect(desk.get_by_role('heading', name='医院随访终端')).to_be_visible()
        panel = desk.locator('#terminal-handoff-register')
        panel.get_by_text('交班原件与助手', exact=True).click()
        panel.get_by_label('交班查询编号（12 位或完整编号）').fill(selected)
        panel.get_by_label('班次开始（北京时间）').fill(shift['start'])
        panel.get_by_label('班次结束（北京时间）').fill(shift['end'])
        panel.get_by_label('向助手提问').fill(row['question'])
        with desk.expect_response('**/api/terminal/handoff-question') as asked:
            panel.get_by_role('button', name='问交班助手').click()
        response = asked.value
        payload = response.request.post_data_json
        assert payload['visit'] == selected and all(payload[key] == value for key, value in shift.items())
        result = check(response.json(), response.status, row, cases, {'visit': selected, **shift})
        region = panel.get_by_role('region', name='交班核对结果')
        expect(region.get_by_role('listitem').filter(has_text=selected[:12])).to_be_visible()
        expect(region).not_to_contain_text(competing[:12])
        assert result['intent_source'] == 'verified_feedback'
        assert all(result[key] for key in ('source_match', 'evidence_match', 'scope_match'))
        return {**result, 'selected_case_visible': True, 'competing_case_visible': False, 'chromium_version': browser.version}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--checkout', default=Path.cwd(), type=Path)
    parser.add_argument('--public-feedback', type=Path)
    parser.add_argument('--chromium', action='store_true')
    output = parser.add_mutually_exclusive_group(required=True)
    output.add_argument('--output', type=Path)
    output.add_argument('--write-feedback', type=Path)
    args = parser.parse_args()
    if args.chromium and not args.public_feedback:
        parser.error('--chromium needs --public-feedback')
    asset = args.checkout / 'continucare_v2/data/ward_question_routes.json'
    sys.path.insert(0, str(args.checkout.resolve()))
    raw = (HERE / 'frozen.json').read_bytes()
    assert sha256(raw).hexdigest() == FROZEN_HASH
    frozen = json.loads(raw)
    if args.write_feedback:
        payload = {
            'version': 1, 'observed': frozen['observed'][0]['question'],
            'independent': frozen['independent'][0]['question'],
            'source': 'shift_window', 'case': 'open',
        }
        with args.write_feedback.open('x', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        return
    queries = requests(frozen)
    public_row = None
    if args.public_feedback:
        public = json.loads(args.public_feedback.read_text())
        if (public['source'], public.get('case', 'open')) != ('shift_window', 'open'):
            raise ValueError('Public control must use the open-work fixture')
        public_row = {'id': 'public-N02', 'question': public['independent'], 'expected_route': 'current_handoff_candidates'}
        queries.append(public_row)
    with tempfile.TemporaryDirectory(prefix='ward-http-') as db_dir:
        path = Path(db_dir) / 'isolated.sqlite'
        store, login_code, cases, shift = seed(path)
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            port = reserve.getsockname()[1]
        origin = f'http://127.0.0.1:{port}'
        cli = [sys.executable, '-P', '-m', 'continucare_v2', '--pilot', '--db', str(path), '--port', str(port)]
        env = {key: value for key, value in os.environ.items() if key in {'PATH', 'LANG', 'LC_ALL'}}
        env.update(PYTHONPATH=str(args.checkout.resolve()), PYTHONDONTWRITEBYTECODE='1')
        process = subprocess.Popen(cli, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            with httpx.Client(base_url=origin, headers={'Origin': origin}, trust_env=False) as client:
                for _ in range(100):
                    try:
                        health = client.get('/preparation')
                        health.raise_for_status()
                        break
                    except httpx.TransportError:
                        if process.poll() is not None:
                            raise RuntimeError('Local pilot process exited during startup: ' + process.stderr.read()) from None
                        time.sleep(0.1)
                else:
                    raise RuntimeError('Local pilot did not listen over HTTP')
                login = client.post('/api/login', json={'code': login_code})
                if login.status_code != 200:
                    raise RuntimeError('Synthetic login failed over HTTP: status ' + str(login.status_code))
                before = snapshot(store)
                results = []
                for row in queries:
                    supplied = {'question': row['question'], 'visit': cases['selected']['visit'], **shift}
                    if row['id'] == 'control-06':
                        del supplied['visit']
                    if row['id'] == 'control-07':
                        del supplied['end']
                    response = client.post('/api/terminal/handoff-question', json=supplied)
                    expected_scope = {key: supplied.get(key, '') for key in ('visit', 'start', 'end')}
                    results.append(check(response.json(), response.status_code, row, cases, expected_scope))
                chromium = browser_public_probe(origin, login_code, cases, shift, public_row) if args.chromium else None
                unchanged = snapshot(store) == before
        finally:
            process.terminate()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
    report = {
        'frozen_sha256': FROZEN_HASH, 'asset_sha256': sha256(asset.read_bytes()).hexdigest(),
        'http_path': '/api/terminal/handoff-question', 'real_loopback_uvicorn': True,
        'business_state_unchanged': unchanged, 'rows': results, 'chromium_public_control': chromium,
    }
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    for row in results:
        print(row['id'], row['status'], row['tools'], row['source_match'], row['evidence_match'], row['scope_match'])
    print('state_unchanged', unchanged)
    if chromium:
        print('chromium', chromium['chromium_version'], chromium['intent_source'], chromium['routing_version'], chromium['selected_case_visible'])


if __name__ == '__main__':
    main()
