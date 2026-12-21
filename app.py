from flask import Flask, render_template, jsonify, request, send_from_directory, g
from werkzeug.security import generate_password_hash, check_password_hash
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import copy
import hashlib
import json
import math
import os
import secrets
import threading
import time
from pymongo import MongoClient

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 2 * 1024 * 1024  # the whole state is a few hundred KB at most
DATA_FILE = os.path.join(os.path.dirname(__file__), 'gc_data.json')

# Web Push (same setup as StryketBoys). Every push path no-ops quietly while these are unset.
VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY')
VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY')
VAPID_CLAIM_EMAIL = os.environ.get('VAPID_CLAIM_EMAIL', 'mailto:admin@example.com')

# Every read-modify-write of the state document runs under this lock. Several players enter hole
# scores at the same time during the round; without it two requests could each load the document,
# change one hole, and the second save would wipe the first one's hole.
_data_lock = threading.RLock()

_db = None


@app.after_request
def security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('Referrer-Policy', 'same-origin')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    if request.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-store'
    return response


def get_db():
    global _db
    if _db is not None:
        return _db
    uri = os.environ.get('MONGODB_URI')
    if not uri:
        return None
    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        client.admin.command('ping')
        _db = client.get_default_database()
        print('Connected to MongoDB')
    except Exception as e:
        print(f'MongoDB connection failed: {e}')
    return _db


def _load_raw():
    db = get_db()
    with open(DATA_FILE, 'r', encoding='utf-8') as f:
        file_data = json.load(f)
    if db is not None:
        doc = db.gc_state.find_one({'_id': 'current'})
        if doc:
            doc.pop('_id')
            new_keys = [k for k in file_data if k not in doc]
            if new_keys:
                for k in new_keys:
                    doc[k] = file_data[k]
                print(f'Migrated new keys to MongoDB: {new_keys}')
                save_data(doc)
            return doc
        if db.gc_state.count_documents({'_id': 'current'}) == 0:
            db.gc_state.insert_one({'_id': 'current', **file_data})
            print('Seeded MongoDB from gc_data.json')
    return file_data


def load_data():
    with _data_lock:
        data = _load_raw()
        if ensure_fields(data):
            save_data(data)
        return data


def save_data(data):
    db = get_db()
    if db is not None:
        db.gc_state.replace_one({'_id': 'current'}, {'_id': 'current', **data}, upsert=True)
        return
    with open(DATA_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ══════════════════════════════════════════════
#  SCORING  (Python port of deriveData() in templates/index.html — keep the two in step)
# ══════════════════════════════════════════════
EKSJO_GK = {'slope': 131, 'cr': 70.9, 'par': 72}
NASSJO_GK = {'slope': 133, 'cr': 71.2, 'par': 72}
EKSJO_GK_LEGACY = [
    (1.3, 0), (2.2, 1), (3.1, 2), (3.9, 3), (4.8, 4), (5.6, 5), (6.5, 6), (7.4, 7), (8.25, 8), (9.1, 9),
    (10.0, 10), (10.8, 11), (11.7, 12), (12.5, 13), (13.4, 14), (14.3, 15), (15.1, 16), (16.0, 17),
    (16.9, 18), (17.7, 19), (18.6, 20), (19.4, 21), (20.3, 22), (21.2, 23), (22.0, 24), (22.9, 25),
    (23.8, 26), (24.6, 27), (25.5, 28), (26.3, 29), (27.2, 30), (28.1, 31), (28.9, 32), (29.8, 33),
    (30.7, 34), (31.5, 35), (32.4, 36),
]
HOLES = 18
HIDDEN_HOLES = range(14, 18)  # 0-based: holes 15–18
# Eksjö GK, gul tee. Par/index per hole from public scorecards (GolfPass/Hole19) — the admin can
# correct them in the Admin tab (course.holes), they are only a starting point.
DEFAULT_HOLES = {
    'eksjo_gk': {
        'par': [4, 5, 3, 4, 4, 4, 3, 5, 4, 4, 3, 4, 5, 4, 4, 3, 5, 4],
        'index': [9, 3, 15, 7, 1, 13, 17, 5, 11, 10, 14, 2, 8, 4, 18, 16, 6, 12],
    },
}


def js_round(x):
    """Math.round() semantics (half up), not Python's banker's rounding."""
    return int(math.floor(x + 0.5))


def parse_num(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(',', '.')
    if s == '':
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_int(v):
    n = parse_num(v)
    return None if n is None else js_round(n)


def spelhcp(hcp, key, year):
    if hcp is None:
        return None
    if not year or year < 2026:
        for max_h, ph in EKSJO_GK_LEGACY:
            if hcp <= max_h:
                return ph
        return 36
    c = NASSJO_GK if key == 'nassjo_gk' else EKSJO_GK
    return js_round(hcp * (c['slope'] / 113) + (c['cr'] - c['par']))


def golf_pts(slag, shcp, par):
    if slag is None or shcp is None:
        return None
    return max(20, min(40, 36 + par - slag + shcp))


def player_skytte_total(p):
    rounds = p.get('skytte_rounds')
    if isinstance(rounds, list):
        vals = [parse_num(v) for v in rounds]
        vals = [v for v in vals if v is not None]
        return sum(vals) if vals else None
    return parse_num(p.get('skytte'))


def nassjo_spelhcp(h):
    if h is None:
        return None
    return js_round(h * (NASSJO_GK['slope'] / 113) + (NASSJO_GK['cr'] - NASSJO_GK['par']))


def scramble_team_hcp9(a, b, round_num):
    lo, hi = min(a, b), max(a, b)
    h18 = nassjo_spelhcp(lo * 0.35 + hi * 0.15)
    return math.ceil(h18 / 2) if round_num == 2 else math.floor(h18 / 2)


def scramble_round_result(sa, sb, ha, hb):
    if sa is None or sb is None:
        return None, None
    na, nb = sa - (ha or 0), sb - (hb or 0)
    if na < nb:
        return 2, 0
    if na > nb:
        return 0, 2
    return 1, 1


def derive(data):
    """Points per player and klan, same numbers the app shows."""
    par = parse_int((data.get('course') or {}).get('par')) or 72
    sk = (data.get('course') or {}).get('slope_table') or 'eksjo_gk'
    year = data.get('year') or 0
    klaner = data.get('klaner') or []

    scr = {k['id']: 0 for k in klaner}
    if data.get('scramble_enabled') and data.get('scramble_matches'):
        def hcp_of(klan, name):
            p = next((s for s in klan['spelare'] if s.get('namn') == name), None) if name else None
            return parse_num(p.get('hcp')) if p else None
        for m in data['scramble_matches']:
            ka = next((k for k in klaner if k['id'] == m.get('klanA')), None)
            kb = next((k for k in klaner if k['id'] == m.get('klanB')), None)
            if not ka or not kb:
                continue
            pa = m.get('playersA') or [None, None]
            pb = m.get('playersB') or [None, None]
            ha = [hcp_of(ka, pa[0]), hcp_of(ka, pa[1])]
            hb = [hcp_of(kb, pb[0]), hcp_of(kb, pb[1])]
            ta = tb = 0
            has_any = False
            for ri, r in enumerate(m.get('rounds') or []):
                tha = scramble_team_hcp9(ha[0], ha[1], ri + 1) if None not in ha else None
                thb = scramble_team_hcp9(hb[0], hb[1], ri + 1) if None not in hb else None
                a, b = scramble_round_result(parse_int(r.get('scoreA')), parse_int(r.get('scoreB')), tha, thb)
                if a is not None:
                    ta += a
                    tb += b
                    has_any = True
            if has_any:
                scr[m['klanA']] = scr.get(m['klanA'], 0) + ta
                scr[m['klanB']] = scr.get(m['klanB'], 0) + tb

    out = []
    for klan in klaner:
        players = []
        for p in klan.get('spelare') or []:
            hcp = parse_num(p.get('hcp'))
            slag = parse_int(p.get('slag'))
            sky = player_skytte_total(p)
            dart = parse_num(p.get('dart'))
            shcp = spelhcp(hcp, sk, year)
            golf = golf_pts(slag, shcp, par)
            dpts = None if dart is None else dart / 4
            parts = [x for x in (golf, sky, dpts) if x is not None]
            players.append({'namn': p.get('namn'), 'name': p.get('gc_name') or p.get('namn'),
                            'golf': golf, 'sky': sky, 'dart_raw': dart, 'dpts': dpts,
                            'tot': sum(parts) if parts else None})
        hs = sorted(h for h in (parse_num(p.get('hcp')) for p in klan.get('spelare') or []) if h is not None)
        kh_raw = hs[0] * 0.2 + hs[1] * 0.15 + hs[2] * 0.1 + hs[3] * 0.05 if len(hs) >= 4 else None
        kslope = spelhcp(kh_raw, sk, year) if kh_raw is not None else None
        gross = parse_int(klan.get('klan_scramble_gross'))
        kslag_gross = gross if gross is not None else parse_int(klan.get('klan_slag'))
        kslag = kslag_gross - kslope if (kslag_gross is not None and kslope is not None) else kslag_gross
        kgolf_scr = None if kslag is None else 36 + par - kslag
        indiv = [p['golf'] for p in players if p['golf'] is not None]
        avg = sum(indiv) / len(players) if players and len(indiv) == len(players) else None
        if (data.get('kgolf_formula') or 'scramble_plus_snitt') != 'scramble':
            kgolf = kgolf_scr + avg if (kgolf_scr is not None and avg is not None) else None
        else:
            kgolf = kgolf_scr
        skys = [p['sky'] for p in players if p['sky'] is not None]
        ksky = sum(skys) / 2 if skys else None
        darts = [p['dpts'] for p in players if p['dpts'] is not None]
        kdart = sum(darts) / 2 if darts else None
        sp = scr.get(klan['id'], 0)
        kparts = [x for x in (kgolf, ksky, kdart) if x is not None]
        ktot = sum(kparts) + (sp if data.get('scramble_enabled') else 0) if kparts else None
        out.append({'id': klan['id'], 'name': klan.get('name'), 'players': players, 'kgolf_scr': kgolf_scr,
                    'kgolf': kgolf, 'ksky': ksky, 'kdart': kdart, 'scramble_pts': sp, 'ktot': ktot})
    return out


def fmt(v):
    if v is None:
        return '–'
    s = f'{v:.2f}'.rstrip('0').rstrip('.')
    return s.replace('.', ',')


# ══════════════════════════════════════════════
#  HOLES, BOLLAR, SELF-HEAL
# ══════════════════════════════════════════════
def course_holes(data):
    holes = (data.get('course') or {}).get('holes')
    if isinstance(holes, list) and len(holes) == HOLES:
        return holes
    return [{'par': 4, 'index': i + 1} for i in range(HOLES)]


def recompute_player(p):
    holes = p.get('holes')
    if isinstance(holes, list):
        p['slag'] = sum(holes) if all(isinstance(h, int) for h in holes) else None


def recompute_klan(k):
    holes = k.get('scramble_holes')
    if isinstance(holes, list):
        k['klan_scramble_gross'] = sum(holes) if all(isinstance(h, int) for h in holes) else None


def holes_played(holes):
    return sum(1 for h in holes or [] if isinstance(h, int))


STARTLISTA_SUBS = {'Mikael Nordin': 'Andreas Milander'}


def compute_startlista(hist):
    """Port of computeStartlista() — pairs (cars) from the previous year's singel ranking."""
    ranked = []
    for klan, dk in zip(hist.get('klaner') or [], derive(hist)):
        for p in dk['players']:
            if p['tot'] is not None:
                ranked.append({'namn': p['namn'], 'klan': klan['id'], 'tot': p['tot']})
    ranked.sort(key=lambda r: -r['tot'])
    n = len(ranked)
    used = [False] * n

    def feasible(i1, i2):
        counts = {}
        rem = 0
        for k in range(n):
            if not used[k] and k not in (i1, i2):
                counts[ranked[k]['klan']] = counts.get(ranked[k]['klan'], 0) + 1
                rem += 1
        return max([0] + list(counts.values())) <= math.ceil(rem / 2)

    pairs = []
    for i in range(n):
        if used[i]:
            continue
        used[i] = True
        partner = -1
        for j in range(i + 1, n):
            if not used[j] and ranked[j]['klan'] != ranked[i]['klan'] and feasible(i, j):
                partner = j
                break
        if partner == -1:
            for j in range(i + 1, n):
                if not used[j] and ranked[j]['klan'] != ranked[i]['klan']:
                    partner = j
                    break
        if partner == -1:
            for j in range(i + 1, n):
                if not used[j]:
                    partner = j
                    break
        if partner != -1:
            used[partner] = True
        pairs.append([ranked[i]['namn']] + ([ranked[partner]['namn']] if partner != -1 else []))
    return [[STARTLISTA_SUBS.get(nm, nm) for nm in pair] for pair in pairs]


def default_bollar(data):
    """Two cars from the start list per boll (Bil 1+2, Bil 3+4, …). Anyone on this year's roster
    the start list doesn't place (a new player) ends up in a last boll of their own."""
    roster = [p.get('namn') for k in data.get('klaner') or [] for p in k.get('spelare') or []]
    history = data.get('history') or []
    prev = max(history, key=lambda h: h.get('year') or 0) if history else None
    pairs = compute_startlista(prev) if prev else []
    bollar = []
    for i in range(0, len(pairs), 2):
        boll = [nm for pair in pairs[i:i + 2] for nm in pair if nm in roster]
        if boll:
            bollar.append(boll)
    placed = {nm for b in bollar for nm in b}
    rest = [nm for nm in roster if nm not in placed]
    for i in range(0, len(rest), 4):
        bollar.append(rest[i:i + 4])
    return bollar


def boll_of(data, namn):
    for b in data.get('bollar') or []:
        if namn in b:
            return b
    return [namn] if namn else []


def klan_of(data, namn):
    for k in data.get('klaner') or []:
        if any(p.get('namn') == namn for p in k.get('spelare') or []):
            return k
    return None


def _first_last(namn):
    parts = (namn or '').strip().split()
    if not parts:
        return '', ''
    cap = lambda w: w[:1].upper() + w[1:]
    # Username = first name, starting password = surname, both with a capital first letter
    # ("David" / "Selander"). Usernames are matched case-insensitively, passwords are not.
    return cap(parts[0]), cap((''.join(parts[1:]) or parts[0]))


ADMIN_USERNAMES = ('david', 'jonas')   # admins when the accounts are first created
SCRAMBLE_SCORER_USERNAMES = ('stefan',)  # may fill in the 4-man scramble without being admin


def ensure_fields(data):
    """Self-heals fields this version needs, the first time it sees a document without them."""
    changed = False
    course = data.setdefault('course', {})
    if not (isinstance(course.get('holes'), list) and len(course['holes']) == HOLES):
        d = DEFAULT_HOLES.get(course.get('slope_table') or 'eksjo_gk', DEFAULT_HOLES['eksjo_gk'])
        course['holes'] = [{'par': d['par'][i], 'index': d['index'][i]} for i in range(HOLES)]
        changed = True
    for klan in data.get('klaner') or []:
        if not isinstance(klan.get('scramble_holes'), list):
            klan['scramble_holes'] = [None] * HOLES
            changed = True
        if not isinstance(klan.get('scramble_drives'), list):   # whose tee shot was used, per hole
            klan['scramble_drives'] = [None] * HOLES
            changed = True
        for p in klan.get('spelare') or []:
            if not isinstance(p.get('holes'), list):
                p['holes'] = [None] * HOLES
                changed = True
    if 'holes_revealed' not in data:
        data['holes_revealed'] = False
        changed = True
    if not data.get('bollar'):
        data['bollar'] = default_bollar(data)
        changed = True
    if 'users' not in data:
        # First run: one account per player on this year's roster. Username = first name,
        # starting password = surname (both capitalised); must be changed at the first login.
        users = []
        for klan in data.get('klaner') or []:
            for p in klan.get('spelare') or []:
                first, last = _first_last(p.get('namn'))
                if not first or any(u['username'].lower() == first.lower() for u in users):
                    continue
                users.append({
                    'username': first, 'display_name': p.get('namn'), 'player': p.get('namn'),
                    'password_hash': generate_password_hash(last), 'must_change_password': True,
                    'is_admin': first.lower() in ADMIN_USERNAMES,
                })
        data['users'] = users
        changed = True
    if '_notified' not in data:
        # First run of this version: record whatever is already true (results already entered, the
        # current leader) as notified, without sending anything — otherwise the first save after the
        # deploy would push a burst of old news.
        data['_notified'] = []
        data['_leader'] = {}
        check_events(data)
        changed = True
    if 'users' in data and 'migration:admin-jonas' not in data.setdefault('_notified', []):
        # Jonas became admin after the accounts already existed (2026-12). Once only, so it can be
        # taken back in Admin → Konton. The marker lives in _notified, which /api/save never touches.
        for u in data['users']:
            if u.get('username', '').lower() == 'jonas':
                u['is_admin'] = True
        data['_notified'].append('migration:admin-jonas')
        changed = True
    if 'users' in data and 'migration:scramble-stefan' not in data['_notified']:
        # Stefan fills in the 4-man scramble together with the admins (2026-12). Once only.
        for u in data['users']:
            if u.get('username', '').lower() in SCRAMBLE_SCORER_USERNAMES:
                u['scramble_scorer'] = True
        data['_notified'].append('migration:scramble-stefan')
        changed = True
    return changed


# ══════════════════════════════════════════════
#  WHAT THE CLIENT MAY SEE
# ══════════════════════════════════════════════
SERVER_ONLY_KEYS = ('users', 'push_log', '_notified', '_leader')


def find_user(data, username):
    username = (username or '').strip().lower()
    for u in data.get('users', []):
        if u.get('username', '').lower() == username:
            return u
    return None


def public_view(data, viewer=None, admin_reveal=False):
    """Everything the client gets. Strips accounts/push data, golf-ID numbers (for everyone but the
    admin), and — until the admin reveals them — holes 15–18 of every player outside the viewer's
    own boll and of every klan's 4-man scramble except the viewer's own klan, together with any
    total those holes would give away."""
    out = {k: copy.deepcopy(v) for k, v in data.items() if k not in SERVER_ONLY_KEYS}
    is_admin = bool(viewer and viewer.get('is_admin'))
    out['users'] = [{'username': u.get('username'), 'display_name': u.get('display_name'),
                     'player': u.get('player'), 'is_admin': bool(u.get('is_admin')),
                     'scramble_scorer': bool(u.get('scramble_scorer'))}
                    for u in data.get('users', [])]
    if not is_admin:
        for year_obj in [out] + (out.get('history') or []):
            for k in year_obj.get('klaner') or []:
                for p in k.get('spelare') or []:
                    p.pop('golf_id', None)
    hide = not data.get('holes_revealed') and not (is_admin and admin_reveal)
    out['holes_hidden'] = hide
    if hide:
        me = viewer.get('player') if viewer else None
        my_boll = set(boll_of(data, me)) if me else set()
        my_klan = klan_of(data, me) if me else None
        for k in out.get('klaner') or []:
            for p in k.get('spelare') or []:
                if p.get('namn') not in my_boll:
                    holes = p.get('holes') or [None] * HOLES
                    if any(isinstance(holes[i], int) for i in HIDDEN_HOLES):
                        p['_hidden_played'] = sum(1 for i in HIDDEN_HOLES if isinstance(holes[i], int))
                    for i in HIDDEN_HOLES:
                        holes[i] = None
                    p['holes'] = holes
                    p['slag'] = None
                    p['_hidden'] = True
            if not my_klan or my_klan.get('id') != k.get('id'):
                holes = k.get('scramble_holes') or [None] * HOLES
                if any(isinstance(holes[i], int) for i in HIDDEN_HOLES):
                    k['_hidden_played'] = sum(1 for i in HIDDEN_HOLES if isinstance(holes[i], int))
                drives = list(k.get('scramble_drives') or [None] * HOLES)
                for i in HIDDEN_HOLES:
                    holes[i] = None
                    drives[i] = None
                k['scramble_holes'] = holes
                k['scramble_drives'] = drives
                k['klan_scramble_gross'] = None
                k['_hidden'] = True
    return out


# ══════════════════════════════════════════════
#  PUSH
# ══════════════════════════════════════════════
PUSH_LOG_MAX = 50
_push_executor = ThreadPoolExecutor(max_workers=1)
PUSH_SYNC = False  # tests flip this to send inline


def _log_push(data, title, body, tag, **extra):
    log = data.setdefault('push_log', [])
    log.append({'at': datetime.now(timezone.utc).isoformat(), 'title': title, 'body': body, 'tag': tag, **extra})
    del log[:-PUSH_LOG_MAX]


def _webpush(sub, payload):
    from pywebpush import webpush
    webpush(subscription_info=sub, data=json.dumps(payload),
            vapid_private_key=VAPID_PRIVATE_KEY, vapid_claims={'sub': VAPID_CLAIM_EMAIL})


def send_push(title, body, tag=None, usernames=None, results_out=None):
    """Sends to everyone (usernames=None) or to the named users. The network part runs outside the
    data lock, so a slow push service never holds up score entry; pruning dead subscriptions and the
    push log are written back afterwards."""
    with _data_lock:
        data = load_data()
        wanted = None if usernames is None else {u.lower() for u in usernames}
        targets = [(u['username'], list(u.get('push_subscriptions') or []))
                   for u in data.get('users', []) if wanted is None or u['username'].lower() in wanted]
        if not (VAPID_PRIVATE_KEY and VAPID_PUBLIC_KEY):
            print(f'send_push: skipped "{title}" — VAPID keys not configured')
            if results_out is not None:
                for name, _ in targets:
                    results_out[name] = 'VAPID-nycklar saknas'
            _log_push(data, title, body, tag, skipped='VAPID keys not configured')
            save_data(data)
            return
    from pywebpush import WebPushException
    dead = {}
    sent = reached = no_sub = 0
    for name, subs in targets:
        if not subs:
            no_sub += 1
            if results_out is not None:
                results_out[name] = 'ingen push registrerad'
            continue
        ok = dropped = failed = 0
        for sub in subs:
            try:
                _webpush(sub, {'title': title, 'body': body, 'tag': tag})
                ok += 1
            except WebPushException as e:
                status = getattr(e.response, 'status_code', None)
                if status in (404, 410):
                    dead.setdefault(name, set()).add(sub.get('endpoint'))
                    dropped += 1
                else:
                    failed += 1
                    print(f'push send failed for {name}: {e}')
            except Exception as e:  # never let one bad subscription stop the rest
                failed += 1
                print(f'push send failed for {name}: {e}')
        sent += ok
        reached += 1 if ok else 0
        if results_out is not None:
            if ok:
                results_out[name] = f'skickad ({ok}/{len(subs)} enhet(er))'
            elif dropped and not failed:
                results_out[name] = 'prenumerationen har gått ut — öppna appen igen'
            else:
                results_out[name] = f'misslyckades ({failed}) — se serverloggen'
    with _data_lock:
        data = load_data()
        for u in data.get('users', []):
            if u['username'] in dead:
                u['push_subscriptions'] = [s for s in u.get('push_subscriptions') or []
                                           if s.get('endpoint') not in dead[u['username']]]
        _log_push(data, title, body, tag, devices_sent=sent, users_reached=reached, users_no_sub=no_sub)
        save_data(data)
    print(f'send_push: "{title}" — {sent} enhet(er), {reached} användare')


def queue_pushes(pushes):
    for p in pushes:
        if PUSH_SYNC:
            send_push(**p)
        else:
            _push_executor.submit(_safe_send, p)


def _safe_send(p):
    try:
        send_push(**p)
    except Exception as e:
        print(f'push job failed: {e}')


def _notify_once(data, key):
    """True the first time a key is seen (and records it)."""
    notified = data.setdefault('_notified', [])
    if key in notified:
        return False
    notified.append(key)
    return True


def users_for_players(data, names):
    names = set(names)
    return [u['username'] for u in data.get('users', []) if u.get('player') in names]


def player_label(p):
    return p.get('gc_name') or p.get('namn')


SCORE_LABELS = {
    'hio': ('🕳️⛳ HOLE IN ONE!', 'hole in one'),
    'albatross': ('🦅🦅 ALBATROSS!', 'albatross'),
    'eagle': ('🦅 Eagle!', 'eagle'),
    'birdie': ('🐦 Birdie!', 'birdie'),
    # Only for the 4-man scramble (asked for: bogeys are news when four players share the ball).
    'bogey': ('😬 Bogey', 'bogey'),
    'double': ('😱 Dubbelbogey', 'dubbelbogey'),
    'triple': ('💀 Trippelbogey', 'trippelbogey'),
}


def score_label(strokes, par, bogeys=False):
    if strokes == 1:
        return 'hio'
    diff = strokes - par
    if diff <= -3:
        return 'albatross'
    if diff == -2:
        return 'eagle'
    if diff == -1:
        return 'birdie'
    if bogeys and diff == 1:
        return 'bogey'
    if bogeys and diff == 2:
        return 'double'
    if bogeys and diff >= 3:
        return 'triple'  # trippel or worse — the text says the actual strokes
    return None


def standings_text(rows):
    return ' · '.join(f'{name} {fmt(v)}' for name, v in rows)


def check_events(data):
    """Result, branch-complete and new-leader pushes. Looks at the current state, not a diff: each
    event has a once-only key in data['_notified'], so a later correction doesn't send it again.
    Everything here is computed on the public view (holes 15–18 hidden) so nothing leaks early."""
    pushes = []
    year = data.get('year')
    hidden = not data.get('holes_revealed')
    pub = public_view(data, None)
    d = {k['id']: k for k in derive(pub)}
    klaner = data.get('klaner') or []
    all_players = [(k, p) for k in klaner for p in k.get('spelare') or []]

    # Resultat inlagt
    for k, p in all_players:
        nm = p.get('namn')
        dp = next((x for x in d[k['id']]['players'] if x['namn'] == nm), None)
        if holes_played(p.get('holes')) == HOLES and _notify_once(data, f'golfdone:{year}:{nm}'):
            if hidden:
                body = f'{player_label(p)} har gått in! Resultatet avslöjas på prisutdelningen 🤫'
            else:
                body = f'{player_label(p)} gick in på {p.get("slag")} slag ({fmt(dp and dp["golf"])} p)'
            pushes.append({'title': '⛳ Inne i klubbhuset', 'body': body, 'tag': f'golfdone-{nm}'})
        rounds = p.get('skytte_rounds') or []
        if len(rounds) >= 4 and all(parse_num(r) is not None for r in rounds[:4]) \
                and _notify_once(data, f'skytte:{year}:{nm}'):
            pushes.append({'title': '🔫 Skytte', 'body': f'{player_label(p)}: {fmt(player_skytte_total(p))} duvor',
                           'tag': f'skytte-{nm}'})
        if parse_num(p.get('dart')) is not None and _notify_once(data, f'dart:{year}:{nm}'):
            pushes.append({'title': '🎯 Dart', 'body': f'{player_label(p)}: {fmt(parse_num(p.get("dart")))} '
                                                      f'({fmt(parse_num(p.get("dart")) / 4)} p)',
                           'tag': f'dart-{nm}'})
    for k in klaner:
        if holes_played(k.get('scramble_holes')) == HOLES and _notify_once(data, f'4man:{year}:{k["id"]}'):
            if hidden:
                body = f'{k.get("name")} är klara med 4-mannascramblen. Resultatet avslöjas på prisutdelningen 🤫'
            else:
                body = f'{k.get("name")}: {k.get("klan_scramble_gross")} slag brutto i 4-mannascramblen'
            pushes.append({'title': '⛳ 4-mannascramble', 'body': body, 'tag': f'4man-{k["id"]}'})
    names = {k['id']: k.get('name') for k in klaner}
    if data.get('scramble_enabled'):
        for m in data.get('scramble_matches') or []:
            for ri, r in enumerate(m.get('rounds') or []):
                if parse_int(r.get('scoreA')) is None or parse_int(r.get('scoreB')) is None:
                    continue
                if not _notify_once(data, f'2v2:{year}:{m.get("id")}:{ri}'):
                    continue
                pushes.append({'title': '⛳ 2v2 Scramble',
                               'body': f'{names.get(m.get("klanA"))} {r.get("scoreA")} – {r.get("scoreB")} '
                                       f'{names.get(m.get("klanB"))} (runda {ri + 1}, brutto)',
                               'tag': f'2v2-{m.get("id")}-{ri}'})

    # Gren klar
    def gren(key, done, title, body):
        if done and all_players and _notify_once(data, f'gren:{year}:{key}'):
            pushes.append({'title': title, 'body': body, 'tag': f'gren-{key}'})

    ranked = lambda attr: sorted(((names[i], v[attr]) for i, v in d.items() if v[attr] is not None),
                                 key=lambda r: -r[1])
    golf_done = all(holes_played(p.get('holes')) == HOLES for _, p in all_players)
    if hidden:
        gren('golf', golf_done, '⛳ Singelgolfen är klar!', 'Alla har gått in. Resultatet avslöjas på prisutdelningen 🤫')
    else:
        top = sorted(((x['name'], x['golf']) for v in d.values() for x in v['players'] if x['golf'] is not None),
                     key=lambda r: -r[1])[:3]
        gren('golf', golf_done, '⛳ Singelgolfen är klar!', 'Topp 3: ' + standings_text(top))
    four_done = all(holes_played(k.get('scramble_holes')) == HOLES for k in klaner)
    gren('4man', four_done, '⛳ 4-mannascramblen är klar!',
         'Resultatet avslöjas på prisutdelningen 🤫' if hidden else standings_text(ranked('kgolf_scr')))
    sky_done = all(len(p.get('skytte_rounds') or []) >= 4 and
                   all(parse_num(r) is not None for r in p['skytte_rounds'][:4]) for _, p in all_players)
    gren('skytte', sky_done, '🔫 Skyttet är klart!', standings_text(ranked('ksky')))
    dart_done = all(parse_num(p.get('dart')) is not None for _, p in all_players)
    gren('dart', dart_done, '🎯 Darten är klar!', standings_text(ranked('kdart')))
    if data.get('scramble_enabled') and data.get('scramble_matches'):
        scr_done = all(parse_int(r.get('scoreA')) is not None and parse_int(r.get('scoreB')) is not None
                       for m in data['scramble_matches'] for r in m.get('rounds') or [])
        gren('2v2', scr_done, '⛳ 2v2 Scramble är klar!', standings_text(ranked('scramble_pts')))

    # Ny ledare (klan total)
    totals = sorted(((i, v['ktot']) for i, v in d.items() if v['ktot'] is not None), key=lambda r: -r[1])
    leader = None
    if totals and (len(totals) == 1 or totals[0][1] > totals[1][1]):
        leader = totals[0][0]
    leaders = data.setdefault('_leader', {})
    prev = leaders.get(str(year))
    if leader is not None and leader != prev:
        if prev is None:
            title, body = '👑 Ny ledare!', f'{names[leader]} tar ledningen med {fmt(totals[0][1])} p'
        else:
            prev_tot = next((v for i, v in totals if i == prev), None)
            title = '👑 Ny ledare!'
            body = f'{names[leader]} går om {names.get(prev)} och leder med {fmt(totals[0][1])} p'
            if prev_tot is not None:
                body += f' ({names.get(prev)} {fmt(prev_tot)} p)'
        pushes.append({'title': title, 'body': body, 'tag': 'leader'})
    if leader is not None:
        leaders[str(year)] = leader
    return pushes


# ══════════════════════════════════════════════
#  AUTH  (signed bearer tokens, same design as StryketBoys)
# ══════════════════════════════════════════════
AUTH_TOKEN_MAX_AGE = 60 * 60 * 24 * 60
AUTH_SECRET_FILE = os.path.join(os.path.dirname(__file__), 'auth_secret.txt')
_auth_serializer = None


def _auth_secret():
    env = os.environ.get('AUTH_SECRET')
    if env:
        return env, True
    db = get_db()
    if db is not None:
        doc = db.gc_meta.find_one({'_id': 'auth_secret'})
        if doc:
            return doc['value'], True
        value = secrets.token_hex(32)
        try:
            db.gc_meta.insert_one({'_id': 'auth_secret', 'value': value})
        except Exception:
            doc = db.gc_meta.find_one({'_id': 'auth_secret'})
            if doc:
                return doc['value'], True
            return value, False
        return value, True
    if os.path.exists(AUTH_SECRET_FILE):
        with open(AUTH_SECRET_FILE, 'r', encoding='utf-8') as f:
            return f.read().strip(), False
    value = secrets.token_hex(32)
    with open(AUTH_SECRET_FILE, 'w', encoding='utf-8') as f:
        f.write(value)
    return value, False


def _serializer():
    global _auth_serializer
    if _auth_serializer is not None:
        return _auth_serializer
    from itsdangerous import URLSafeTimedSerializer
    secret, durable = _auth_secret()
    s = URLSafeTimedSerializer(secret, salt='gc-auth')
    if durable:
        _auth_serializer = s
    return s


def _password_fingerprint(user):
    return hashlib.sha256((user.get('password_hash') or '').encode('utf-8')).hexdigest()[:16]


def issue_token(user):
    return _serializer().dumps({'u': user['username'], 'pf': _password_fingerprint(user)})


def _authed_user(data):
    from itsdangerous import BadSignature
    header = request.headers.get('Authorization', '')
    if not header.startswith('Bearer '):
        return None
    try:
        payload = _serializer().loads(header[7:].strip(), max_age=AUTH_TOKEN_MAX_AGE)
    except BadSignature:
        return None
    user = find_user(data, payload.get('u'))
    if not user or payload.get('pf') != _password_fingerprint(user) or user.get('must_change_password'):
        return None
    return user


def _require_login(data):
    user = _authed_user(data)
    g.auth_status = 401 if user is None else None
    return user


def _require_scramble_scorer(data, klan):
    """The 4-man scramble scorecard: admins and accounts with scramble_scorer (Stefan), and only for
    their own klan — David enters Selander, Jonas Norrby, Stefan Lyrinder."""
    user = _require_login(data)
    if user is None:
        return None
    own = klan_of(data, user.get('player'))
    if not (user.get('is_admin') or user.get('scramble_scorer')) or not klan or not own \
            or own.get('id') != klan.get('id'):
        g.auth_status = 403
        return None
    return user


def _require_admin(data):
    user = _require_login(data)
    if user is not None and not user.get('is_admin'):
        g.auth_status = 403
        return None
    return user


def _auth_error():
    if getattr(g, 'auth_status', 401) == 403:
        return jsonify({'status': 'error', 'error_code': 'FORBIDDEN', 'message': 'Du har inte behörighet till det här.'}), 403
    return jsonify({'status': 'error', 'error_code': 'AUTH', 'message': 'Du behöver logga in igen.'}), 401


def _err(msg, status=400):
    return jsonify({'status': 'error', 'message': msg}), status


# Simple brute-force brake on /api/login: at most LOGIN_MAX_FAILS wrong passwords per username
# (and per client IP) within LOGIN_WINDOW_S.
LOGIN_MAX_FAILS = 8
LOGIN_WINDOW_S = 15 * 60
_login_fails = {}


def _login_blocked(keys):
    now = time.time()
    for k in keys:
        _login_fails[k] = [t for t in _login_fails.get(k, []) if now - t < LOGIN_WINDOW_S]
        if len(_login_fails[k]) >= LOGIN_MAX_FAILS:
            return True
    return False


def _login_failed(keys):
    for k in keys:
        _login_fails.setdefault(k, []).append(time.time())


def _client_ip():
    fwd = request.headers.get('X-Forwarded-For', '')
    return (fwd.split(',')[0].strip() if fwd else request.remote_addr) or '?'


# ══════════════════════════════════════════════
#  ROUTES
# ══════════════════════════════════════════════
@app.route('/api/health')
def health():
    return jsonify({'db': 'mongodb' if get_db() is not None else 'file'})


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/favicon.ico')
def favicon_ico():
    return send_from_directory('static', 'favicon.ico', mimetype='image/x-icon')


@app.route('/favicon.png')
def favicon_png():
    return send_from_directory('static', 'favicon.png', mimetype='image/png')


@app.route('/manifest.json')
def manifest():
    return send_from_directory('static', 'manifest.json', mimetype='application/manifest+json')


@app.route('/service-worker.js')
def service_worker():
    resp = send_from_directory('static', 'sw.js', mimetype='application/javascript')
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/api/data')
def get_data():
    data = load_data()
    viewer = _authed_user(data)
    return jsonify(public_view(data, viewer, admin_reveal=request.args.get('reveal') == '1'))


@app.route('/api/save', methods=['POST'])
def save():
    """Admin-only save of the whole year (names, HCP, skytte, dart, 2v2, lock, history …). Hole
    scores, bollar, the reveal flag, course holes, food lists and everything account-related are
    always the server's own copy — those have their own endpoints, and an admin's open tab must
    never overwrite hole scores players entered in the meantime."""
    incoming = request.get_json(silent=True)
    if not isinstance(incoming, dict) or not isinstance(incoming.get('klaner'), list):
        return _err('Ogiltig data')
    with _data_lock:
        data = load_data()
        if not _require_admin(data):
            return _auth_error()
        if incoming.get('year') != data.get('year'):
            return _err('Året har ändrats sedan sidan laddades – ladda om.', 409)
        for key in SERVER_ONLY_KEYS + ('bollar', 'holes_revealed', 'mat_och_dryck'):
            if key in data:
                incoming[key] = data[key]
            else:
                incoming.pop(key, None)
        incoming.pop('holes_hidden', None)
        incoming.setdefault('course', {})['holes'] = course_holes(data)
        renames = {}
        old_klaner = data.get('klaner') or []
        if len(incoming['klaner']) != len(old_klaner):
            return _err('Klanerna matchar inte – ladda om.', 409)
        for ki, klan in enumerate(incoming['klaner']):
            old_k = old_klaner[ki]
            if not isinstance(klan, dict) or klan.get('id') != old_k.get('id') \
                    or len(klan.get('spelare') or []) != len(old_k.get('spelare') or []):
                return _err('Klanerna matchar inte – ladda om.', 409)
            for key in ('scramble_holes', 'scramble_drives', 'klan_scramble_gross', 'klan_slag', '_hidden', '_hidden_played'):
                if key in old_k:
                    klan[key] = old_k[key]
                else:
                    klan.pop(key, None)
            for pi, p in enumerate(klan['spelare']):
                old_p = old_k['spelare'][pi]
                for key in ('holes', 'slag', 'golf_id'):
                    if key in old_p:
                        p[key] = old_p[key]
                for key in ('_hidden', '_hidden_played'):
                    p.pop(key, None)
                if p.get('namn') != old_p.get('namn'):
                    renames[old_p.get('namn')] = p.get('namn')
        for old, new in renames.items():
            incoming['bollar'] = [[new if nm == old else nm for nm in b] for b in incoming.get('bollar') or []]
            for u in incoming.get('users') or []:
                if u.get('player') == old:
                    u['player'] = new
            for k in incoming.get('klaner') or []:
                k['scramble_drives'] = [new if nm == old else nm for nm in k.get('scramble_drives') or [None] * HOLES]
        pushes = check_events(incoming)
        save_data(incoming)
    queue_pushes(pushes)
    return jsonify({'status': 'ok', 'message': 'Sparat!'})


def _find_player(data, namn):
    for k in data.get('klaner') or []:
        for p in k.get('spelare') or []:
            if p.get('namn') == namn:
                return k, p
    return None, None


def _parse_strokes(v):
    if v is None or v == '':
        return None, None
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        return None, 'Ogiltigt antal slag'
    n = parse_num(v)
    if n is None or n != int(n) or not 1 <= n <= 15:
        return None, 'Antal slag måste vara 1–15'
    return int(n), None


@app.route('/api/score/hole', methods=['POST'])
def score_hole():
    """A player's (or the admin's) score on one hole of the singel round. A player may only enter
    for themselves and the others in the same boll."""
    payload = request.get_json(silent=True) or {}
    strokes, error = _parse_strokes(payload.get('strokes'))
    if error:
        return _err(error)
    try:
        h = int(payload.get('hole')) - 1
    except (TypeError, ValueError):
        return _err('Ogiltigt hål')
    if not 0 <= h < HOLES:
        return _err('Ogiltigt hål')
    pushes = []
    with _data_lock:
        data = load_data()
        user = _require_login(data)
        if not user:
            return _auth_error()
        if data.get('locked'):
            return _err('Året är låst.', 403)
        klan, p = _find_player(data, payload.get('player'))
        if not p:
            return _err('Okänd spelare', 404)
        if not user.get('is_admin') and p.get('namn') not in boll_of(data, user.get('player')):
            g.auth_status = 403
            return _auth_error()
        p['holes'][h] = strokes
        recompute_player(p)
        # Pushes for a hole wait until the boll moves on to the next hole (/api/score/hole-done), so a
        # score that is still being set doesn't go out. Entering a later hole counts as moving on.
        pushes += _hole_pushes(data, klan, p, range(h))
        if p.get('slag') is None:   # a finished card waits for "Runda klar" so its birdie comes first
            pushes += check_events(data)
        save_data(data)
        result = {'status': 'ok', 'holes': p['holes'], 'slag': p.get('slag')}
    queue_pushes(pushes)
    return jsonify(result)


def _hole_pushes(data, klan, p, holes):
    """Birdie/eagle/albatross/HIO pushes for the given hole indexes of one player, once each."""
    pushes = []
    ch = course_holes(data)
    for h in holes:
        strokes = (p.get('holes') or [None] * HOLES)[h]
        if strokes is None:
            continue
        par = int(ch[h].get('par') or 4)
        label = score_label(strokes, par)
        if label and _notify_once(data, f'score:{data.get("year")}:{p["namn"]}:{h + 1}:{label}'):
            title, word = SCORE_LABELS[label]
            hidden = h in HIDDEN_HOLES and not data.get('holes_revealed')
            pushes.append({
                'title': title,
                'body': f'{player_label(p)} ({klan.get("name")}) gjorde {word} på hål {h + 1} (par {par})!',
                'tag': f'score-{p["namn"]}-{h + 1}',
                'usernames': users_for_players(data, boll_of(data, p['namn'])) if hidden else None,
            })
    return pushes


@app.route('/api/score/hole-done', methods=['POST'])
def score_hole_done():
    """The boll has left a hole (next hole, or "Runda klar" on 18): send the pushes for that hole
    and the ones before it that haven't gone out yet."""
    payload = request.get_json(silent=True) or {}
    try:
        h = int(payload.get('hole'))
    except (TypeError, ValueError):
        return _err('Ogiltigt hål')
    if not 1 <= h <= HOLES:
        return _err('Ogiltigt hål')
    names = payload.get('players')
    if not isinstance(names, list) or not names:
        return _err('Inga spelare')
    pushes = []
    with _data_lock:
        data = load_data()
        user = _require_login(data)
        if not user:
            return _auth_error()
        allowed = None if user.get('is_admin') else set(boll_of(data, user.get('player')))
        for namn in names[:12]:
            klan, p = _find_player(data, namn)
            if p and (allowed is None or p.get('namn') in allowed):
                pushes += _hole_pushes(data, klan, p, range(h))
        pushes += check_events(data)
        save_data(data)
    queue_pushes(pushes)
    return jsonify({'status': 'ok', 'sent': len(pushes)})


@app.route('/api/score/scramble-hole', methods=['POST'])
def score_scramble_hole():
    """A klan's score on one hole of the 4-man scramble. Admin only."""
    payload = request.get_json(silent=True) or {}
    strokes, error = _parse_strokes(payload.get('strokes'))
    if error:
        return _err(error)
    try:
        h = int(payload.get('hole')) - 1
    except (TypeError, ValueError):
        return _err('Ogiltigt hål')
    if not 0 <= h < HOLES:
        return _err('Ogiltigt hål')
    pushes = []
    with _data_lock:
        data = load_data()
        klan = _klan_by_id(data, payload.get('klan'))
        if not klan:
            return _err('Okänd klan', 404)
        if not _require_scramble_scorer(data, klan):
            return _auth_error()
        if data.get('locked'):
            return _err('Året är låst.', 403)
        klan['scramble_holes'][h] = strokes
        recompute_klan(klan)
        # Like the singel scorecard: a hole's push waits until the klan moves on (scramble-hole-done);
        # entering a later hole counts as moving on.
        pushes += _scramble_hole_pushes(data, klan, range(h))
        if klan.get('klan_scramble_gross') is None:   # a finished round waits for "Runda klar"
            pushes += check_events(data)
        save_data(data)
        result = {'status': 'ok', 'scramble_holes': klan['scramble_holes'], 'klan_scramble_gross': klan.get('klan_scramble_gross')}
    queue_pushes(pushes)
    return jsonify(result)


def _scramble_hole_pushes(data, klan, holes):
    """4-man pushes (birdie … HIO and bogey … trippelbogey) for the given hole indexes, once each."""
    pushes = []
    ch = course_holes(data)
    for h in holes:
        strokes = (klan.get('scramble_holes') or [None] * HOLES)[h]
        if strokes is None:
            continue
        par = int(ch[h].get('par') or 4)
        label = score_label(strokes, par, bogeys=True)
        if label and _notify_once(data, f'4manscore:{data.get("year")}:{klan["id"]}:{h + 1}:{label}'):
            title, word = SCORE_LABELS[label]
            hidden = h in HIDDEN_HOLES and not data.get('holes_revealed')
            members = [p.get('namn') for p in klan.get('spelare') or []]
            if label in ('bogey', 'double', 'triple'):
                extra = ' Eller värre…' if strokes - par > 3 else ''
                body = f'{klan.get("name")} gjorde {word} på hål {h + 1} – {strokes} slag på ett par {par} i 4-mannascramblen.{extra}'
            else:
                body = f'{klan.get("name")} gjorde {word} på hål {h + 1} (par {par}) i 4-mannascramblen!'
            pushes.append({
                'title': title,
                'body': body,
                'tag': f'4manscore-{klan["id"]}-{h + 1}',
                'usernames': users_for_players(data, members) if hidden else None,
            })
    return pushes


def _klan_by_id(data, klan_id):
    return next((k for k in data.get('klaner') or [] if k.get('id') == klan_id), None)


@app.route('/api/score/scramble-hole-done', methods=['POST'])
def score_scramble_hole_done():
    """The klan has left a hole of the 4-man scramble: send that hole's push (and earlier ones not sent)."""
    payload = request.get_json(silent=True) or {}
    try:
        h = int(payload.get('hole'))
    except (TypeError, ValueError):
        return _err('Ogiltigt hål')
    if not 1 <= h <= HOLES:
        return _err('Ogiltigt hål')
    pushes = []
    with _data_lock:
        data = load_data()
        klan = _klan_by_id(data, payload.get('klan'))
        if not klan:
            return _err('Okänd klan', 404)
        if not _require_scramble_scorer(data, klan):
            return _auth_error()
        pushes += _scramble_hole_pushes(data, klan, range(h))
        pushes += check_events(data)
        save_data(data)
    queue_pushes(pushes)
    return jsonify({'status': 'ok', 'sent': len(pushes)})


@app.route('/api/score/scramble-drive', methods=['POST'])
def score_scramble_drive():
    """Whose tee shot the klan used on one hole of the 4-man scramble (or null). Admin only."""
    payload = request.get_json(silent=True) or {}
    try:
        h = int(payload.get('hole')) - 1
    except (TypeError, ValueError):
        return _err('Ogiltigt hål')
    if not 0 <= h < HOLES:
        return _err('Ogiltigt hål')
    with _data_lock:
        data = load_data()
        klan = _klan_by_id(data, payload.get('klan'))
        if not klan:
            return _err('Okänd klan', 404)
        if not _require_scramble_scorer(data, klan):
            return _auth_error()
        if data.get('locked'):
            return _err('Året är låst.', 403)
        player = payload.get('player')
        if player is not None and player not in [p.get('namn') for p in klan.get('spelare') or []]:
            return _err('Spelaren är inte med i klanen')
        klan['scramble_drives'][h] = player
        save_data(data)
        result = {'status': 'ok', 'scramble_drives': klan['scramble_drives']}
    return jsonify(result)


@app.route('/api/mat', methods=['POST'])
def save_mat():
    """Mat och dryck — any logged-in player may edit the shopping lists."""
    payload = request.get_json(silent=True) or {}
    mat = payload.get('mat_och_dryck')
    if not isinstance(mat, dict):
        return _err('Ogiltig data')
    with _data_lock:
        data = load_data()
        if not _require_login(data):
            return _auth_error()
        data['mat_och_dryck'] = mat
        save_data(data)
    return jsonify({'status': 'ok'})


@app.route('/api/login', methods=['POST'])
def login():
    payload = request.get_json(silent=True) or {}
    username = (payload.get('username') or '').strip().lower()
    keys = [f'u:{username}', f'ip:{_client_ip()}']
    if _login_blocked(keys):
        return _err('För många felaktiga försök. Vänta en kvart och försök igen.', 429)
    with _data_lock:
        data = load_data()
        user = find_user(data, username)
        if not user or not check_password_hash(user.get('password_hash', ''), payload.get('password') or ''):
            _login_failed(keys)
            return _err('Fel användarnamn eller lösenord', 401)
        user['last_login'] = datetime.now(timezone.utc).isoformat()
        save_data(data)
    must_change = bool(user.get('must_change_password'))
    return jsonify({'status': 'ok', 'username': user['username'], 'display_name': user.get('display_name'),
                    'player': user.get('player'), 'is_admin': bool(user.get('is_admin')),
                    'scramble_scorer': bool(user.get('scramble_scorer')),
                    'must_change_password': must_change, 'token': None if must_change else issue_token(user)})


@app.route('/api/change-password', methods=['POST'])
def change_password():
    payload = request.get_json(silent=True) or {}
    username = (payload.get('username') or '').strip().lower()
    keys = [f'u:{username}', f'ip:{_client_ip()}']
    if _login_blocked(keys):
        return _err('För många felaktiga försök. Vänta en kvart och försök igen.', 429)
    with _data_lock:
        data = load_data()
        user = find_user(data, username)
        if not user or not check_password_hash(user.get('password_hash', ''), payload.get('current_password') or ''):
            _login_failed(keys)
            return _err('Fel nuvarande lösenord', 401)
        new_password = (payload.get('new_password') or '').strip()
        if len(new_password) < 6:
            return _err('Nytt lösenord måste vara minst 6 tecken')
        if check_password_hash(user['password_hash'], new_password):
            return _err('Välj ett annat lösenord än det gamla')
        user['password_hash'] = generate_password_hash(new_password)
        user['must_change_password'] = False
        save_data(data)
    return jsonify({'status': 'ok', 'token': issue_token(user)})


@app.route('/api/push/vapid-public-key')
def vapid_public_key():
    return jsonify({'key': VAPID_PUBLIC_KEY})


@app.route('/api/push/subscribe', methods=['POST'])
def push_subscribe():
    # Needs a login (unlike StryketBoys): pushes about holes 15–18 go only to the boll, so letting
    # anyone register a browser under someone else's name would leak them.
    payload = request.get_json(silent=True) or {}
    sub = payload.get('subscription')
    if not isinstance(sub, dict) or not isinstance(sub.get('endpoint'), str) \
            or not sub['endpoint'].startswith('https://'):
        return _err('Ogiltig prenumeration')
    with _data_lock:
        data = load_data()
        user = _require_login(data)
        if not user:
            return _auth_error()
        subs = user.setdefault('push_subscriptions', [])
        subs[:] = [s for s in subs if s.get('endpoint') != sub['endpoint']]
        subs.append({'endpoint': sub['endpoint'], 'keys': sub.get('keys') or {}})
        del subs[:-5]
        save_data(data)
    return jsonify({'status': 'ok'})


@app.route('/api/push/test', methods=['POST'])
def push_test():
    data = load_data()
    user = _require_login(data)
    if not user:
        return _auth_error()
    results = {}
    send_push('Testnotis ⛳', 'Om du ser detta funkar pushnotiserna!', 'test', [user['username']], results)
    return jsonify({'status': 'ok', 'delivery': results})


# ── ADMIN ──
@app.route('/api/admin/overview')
def admin_overview():
    data = load_data()
    if not _require_admin(data):
        return _auth_error()
    roster = [p.get('namn') for k in data.get('klaner') or [] for p in k.get('spelare') or []]
    users = [{'username': u.get('username'), 'display_name': u.get('display_name'), 'player': u.get('player'),
              'player_missing': u.get('player') not in roster, 'is_admin': bool(u.get('is_admin')),
              'scramble_scorer': bool(u.get('scramble_scorer')),
              'must_change_password': bool(u.get('must_change_password')), 'last_login': u.get('last_login'),
              'push_subscription_count': len(u.get('push_subscriptions') or [])}
             for u in data.get('users', [])]
    linked = {u.get('player') for u in data.get('users', [])}
    return jsonify({'status': 'ok', 'users': users, 'players_without_account': [nm for nm in roster if nm not in linked],
                    'push_log': list(reversed(data.get('push_log') or [])), 'vapid': bool(VAPID_PRIVATE_KEY and VAPID_PUBLIC_KEY)})


@app.route('/api/admin/create-user', methods=['POST'])
def admin_create_user():
    payload = request.get_json(silent=True) or {}
    with _data_lock:
        data = load_data()
        if not _require_admin(data):
            return _auth_error()
        player = payload.get('player')
        if not _find_player(data, player)[1]:
            return _err('Okänd spelare', 404)
        first, last = _first_last(player)
        username = (payload.get('username') or first).strip()
        password = (payload.get('password') or last).strip()
        if not username or not password:
            return _err('Användarnamn och lösenord krävs')
        if find_user(data, username):
            return _err(f'Användarnamnet "{username}" finns redan')
        data['users'].append({'username': username, 'display_name': player, 'player': player,
                              'password_hash': generate_password_hash(password),
                              'must_change_password': True, 'is_admin': False})
        save_data(data)
    return jsonify({'status': 'ok', 'username': username, 'password': password})


@app.route('/api/admin/reset-password', methods=['POST'])
def admin_reset_password():
    payload = request.get_json(silent=True) or {}
    with _data_lock:
        data = load_data()
        if not _require_admin(data):
            return _auth_error()
        target = find_user(data, payload.get('target_username'))
        if not target:
            return _err('Okänd användare', 404)
        new_password = (payload.get('new_password') or '').strip()
        if not new_password:
            return _err('Nytt lösenord krävs')
        target['password_hash'] = generate_password_hash(new_password)
        target['must_change_password'] = True
        save_data(data)
    return jsonify({'status': 'ok'})


@app.route('/api/admin/set-admin', methods=['POST'])
def admin_set_admin():
    payload = request.get_json(silent=True) or {}
    with _data_lock:
        data = load_data()
        me = _require_admin(data)
        if not me:
            return _auth_error()
        target = find_user(data, payload.get('target_username'))
        if not target:
            return _err('Okänd användare', 404)
        make_admin = bool(payload.get('is_admin'))
        if not make_admin and target.get('username') == me.get('username'):
            return _err('Du kan inte ta bort din egen admin-behörighet.')
        target['is_admin'] = make_admin
        save_data(data)
    return jsonify({'status': 'ok'})


@app.route('/api/admin/set-scramble-scorer', methods=['POST'])
def admin_set_scramble_scorer():
    payload = request.get_json(silent=True) or {}
    with _data_lock:
        data = load_data()
        if not _require_admin(data):
            return _auth_error()
        target = find_user(data, payload.get('target_username'))
        if not target:
            return _err('Okänd användare', 404)
        target['scramble_scorer'] = bool(payload.get('scramble_scorer'))
        save_data(data)
    return jsonify({'status': 'ok'})


@app.route('/api/admin/push-broadcast', methods=['POST'])
def admin_push_broadcast():
    payload = request.get_json(silent=True) or {}
    data = load_data()
    if not _require_admin(data):
        return _auth_error()
    title = (payload.get('title') or '').strip()[:120]
    body = (payload.get('body') or '').strip()[:500]
    if not title or not body:
        return _err('Titel och text krävs')
    targets = payload.get('targets')
    usernames = None if not targets or targets == 'all' else [str(t) for t in targets]
    delivery = {}
    send_push(title, body, 'admin-broadcast', usernames, delivery)
    return jsonify({'status': 'ok', 'delivery': delivery})


@app.route('/api/admin/reveal', methods=['POST'])
def admin_reveal():
    payload = request.get_json(silent=True) or {}
    revealed = bool(payload.get('revealed'))
    pushes = []
    with _data_lock:
        data = load_data()
        if not _require_admin(data):
            return _auth_error()
        was = bool(data.get('holes_revealed'))
        data['holes_revealed'] = revealed
        if revealed and not was and _notify_once(data, f'reveal:{data.get("year")}'):
            d = derive(data)
            top = sorted(((x['name'], x['golf']) for k in d for x in k['players'] if x['golf'] is not None),
                         key=lambda r: -r[1])[:3]
            body = 'Hål 15–18 är avslöjade.'
            if top:
                body += ' Singelgolf topp 3: ' + standings_text(top)
            pushes.append({'title': '🏁 Resultatet är avslöjat!', 'body': body, 'tag': 'reveal'})
        if revealed:
            pushes += check_events(data)
        save_data(data)
    queue_pushes(pushes)
    return jsonify({'status': 'ok', 'holes_revealed': revealed})


@app.route('/api/admin/bollar', methods=['POST'])
def admin_bollar():
    payload = request.get_json(silent=True) or {}
    bollar = payload.get('bollar')
    with _data_lock:
        data = load_data()
        if not _require_admin(data):
            return _auth_error()
        if payload.get('reset'):
            data['bollar'] = default_bollar(data)
        else:
            roster = {p.get('namn') for k in data.get('klaner') or [] for p in k.get('spelare') or []}
            if not isinstance(bollar, list) or not all(isinstance(b, list) for b in bollar):
                return _err('Ogiltiga bollar')
            seen = set()
            clean = []
            for b in bollar:
                b = [nm for nm in b if nm in roster and nm not in seen]
                seen.update(b)
                if b:
                    clean.append(b)
            data['bollar'] = clean
        save_data(data)
        result = data['bollar']
    return jsonify({'status': 'ok', 'bollar': result})


@app.route('/api/admin/course-holes', methods=['POST'])
def admin_course_holes():
    payload = request.get_json(silent=True) or {}
    holes = payload.get('holes')
    if not isinstance(holes, list) or len(holes) != HOLES:
        return _err('18 hål krävs')
    clean = []
    for h in holes:
        par, idx = parse_int((h or {}).get('par')), parse_int((h or {}).get('index'))
        if par not in (3, 4, 5, 6) or idx is None or not 1 <= idx <= 18:
            return _err('Par måste vara 3–6 och index 1–18')
        clean.append({'par': par, 'index': idx})
    with _data_lock:
        data = load_data()
        if not _require_admin(data):
            return _auth_error()
        data['course']['holes'] = clean
        data['course']['par'] = sum(h['par'] for h in clean)
        save_data(data)
    return jsonify({'status': 'ok', 'holes': clean})


@app.route('/api/admin/new-year', methods=['POST'])
def admin_new_year():
    """Archives the current year into history and starts the next with the same klaner/players and
    every score cleared (was done client-side before and saved through /api/save)."""
    with _data_lock:
        data = load_data()
        if not _require_admin(data):
            return _auth_error()
        snapshot = {
            'year': data.get('year'),
            'course': copy.deepcopy(data.get('course')),
            'klaner': copy.deepcopy(data.get('klaner')),
            'kgolf_formula': data.get('kgolf_formula') or 'scramble_plus_snitt',
            'locked': False,
            'holes_revealed': True,
            'bollar': copy.deepcopy(data.get('bollar') or []),
        }
        if data.get('scramble_enabled'):
            snapshot.update({'scramble_enabled': True, 'scramble_course': data.get('scramble_course'),
                             'scramble_matches': copy.deepcopy(data.get('scramble_matches') or [])})
        if data.get('mat_och_dryck'):
            snapshot['mat_och_dryck'] = copy.deepcopy(data['mat_och_dryck'])
        data.setdefault('history', []).insert(0, snapshot)
        data['year'] = (data.get('year') or 2026) + 1
        data['locked'] = False
        data['holes_revealed'] = False
        for klan in data.get('klaner') or []:
            klan['klan_slag'] = None
            klan['klan_scramble_gross'] = None
            klan['scramble_holes'] = [None] * HOLES
            klan['scramble_drives'] = [None] * HOLES
            for p in klan.get('spelare') or []:
                p.update({'slag': None, 'skytte': None, 'dart': None,
                          'skytte_rounds': [None] * 4, 'holes': [None] * HOLES})
        for m in data.get('scramble_matches') or []:
            m['playersA'] = [None, None]
            m['playersB'] = [None, None]
            m['rounds'] = [{'scoreA': None, 'scoreB': None}, {'scoreA': None, 'scoreB': None}]
        if (data.get('mat_och_dryck') or {}).get('mat'):
            data['mat_och_dryck']['mat'] = {'frukost': [], 'lunch': [], 'middag': []}
        data['bollar'] = default_bollar(data)
        save_data(data)
        year = data['year']
    return jsonify({'status': 'ok', 'year': year})


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5001))
    print(f'GC-appen körs på http://localhost:{port}')
    app.run(debug=True, port=port)
