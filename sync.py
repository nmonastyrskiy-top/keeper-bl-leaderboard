#!/usr/bin/env python3
"""Keeper · Blockchain Life public leaderboard: builds site/board.json.

  1. Typeform (form UKZv00E5): every completed entry's TON address.
  2. Metabase (dbt_perps.dim_perps_wallet): TON wallet -> Lighter perps account.
  3. Lighter public API: live volume and PnL for the contest window.
  4. Writes board.json with shortened addresses only (first 4 + last 4 characters).

Keys come from environment variables (GitHub Actions secrets) or, on the Mac, the Keychain:
  TYPEFORM_TOKEN   / keychain service keeper-bl-typeform
  METABASE_API_KEY / keychain service keeper-bl-metabase

  python3 sync.py                 # writes site/board.json
  python3 sync.py --last-hours 24 # test window instead of 1 Dec
  python3 sync.py --test-raw 0:abc...,0:def...   # skip Typeform, use these raw addresses
"""
import base64, json, os, subprocess, sys, time, urllib.request, datetime as dt
from concurrent.futures import ThreadPoolExecutor

FORM_ID = 'UKZv00E5'
TON_FIELD = 'ton_address'
METABASE = 'https://tonkeeper.metabaseapp.com'
LIGHTER = 'https://mainnet.zklighter.elliot.ai/api/v1'
DIM_PERPS_WALLET = 13628  # dbt_perps.dim_perps_wallet, db 2
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'site', 'board.json')

# Contest window: 1 Dec 2026, 00:00-24:00 Dubai time (UTC+4)
W0 = int(dt.datetime(2026, 11, 30, 20, 0, tzinfo=dt.timezone.utc).timestamp())
W1 = int(dt.datetime(2026, 12, 1, 20, 0, tzinfo=dt.timezone.utc).timestamp())


def secret(env, service):
    v = os.environ.get(env)
    if v:
        return v.strip()
    return subprocess.check_output(['security', 'find-generic-password', '-a', 'keeper', '-s', service, '-w']).decode().strip()


def http(url, data=None, headers=None, timeout=30):
    body = json.dumps(data).encode() if data is not None else None
    h = {'Content-Type': 'application/json', 'User-Agent': 'keeper-stand-board/1.0'}
    h.update(headers or {})
    with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=h), timeout=timeout) as r:
        return r.read().decode()


def crc16(data):
    c = 0
    for b in data:
        c ^= b << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
    return c


def to_raw(addr):
    """Any TON address spelling -> raw 'wc:hex' (lowercase), or None if it isn't a valid address."""
    a = (addr or '').strip().replace(' ', '')
    if ':' in a:
        wc, h = a.split(':', 1)
        if wc in ('0', '-1') and len(h) == 64 and all(c in '0123456789abcdefABCDEF' for c in h):
            return wc + ':' + h.lower()
        return None
    if len(a) != 48:
        return None
    try:
        b = base64.urlsafe_b64decode(a.replace('+', '-').replace('/', '_'))
    except Exception:
        return None
    if len(b) != 36 or crc16(b[:34]) != int.from_bytes(b[34:], 'big'):
        return None
    if (b[0] & 0x7F) not in (0x11, 0x51):
        return None
    wc = b[1] - 256 if b[1] > 127 else b[1]
    if wc not in (0, -1):
        return None
    return f'{wc}:{b[2:34].hex()}'


def mask(addr):
    a = addr.strip()
    if ':' in a:
        a = a.split(':', 1)[1]
    return a[:4] + '…' + a[-4:] if len(a) > 10 else a


def typeform_entries(token):
    """[(typed_address, submitted_at)] for completed responses, oldest first."""
    out, before = [], None
    for _ in range(50):
        url = f'https://api.typeform.com/forms/{FORM_ID}/responses?page_size=1000&completed=true&sort=submitted_at,desc'
        if before:
            url += '&before=' + before
        d = json.loads(http(url, headers={'Authorization': 'Bearer ' + token}))
        items = d.get('items', [])
        for it in items:
            for ans in it.get('answers') or []:
                if ans.get('field', {}).get('ref') == TON_FIELD and ans.get('text'):
                    out.append((ans['text'], it.get('submitted_at', '')))
        if len(items) < 1000:
            break
        before = items[-1]['token']
    out.sort(key=lambda x: x[1])
    return out


def accounts_for(raws, mb_key):
    out = {}
    F = lambda n, t: ['field', n, {'base-type': t}]
    raws = sorted(raws)
    for i in range(0, len(raws), 500):
        q = {'database': 2, 'type': 'query', 'query': {
            'source-table': DIM_PERPS_WALLET,
            'fields': [F('user_wallet_address', 'type/Text'), F('account_index', 'type/Integer'), F('account_indexes', 'type/*')],
            'filter': ['=', F('user_wallet_address', 'type/Text')] + raws[i:i + 500],
            'limit': 5000}}
        r = json.loads(http(METABASE + '/api/dataset', q, {'x-api-key': mb_key}, timeout=90))
        if r.get('error'):
            raise RuntimeError('metabase: ' + str(r['error'])[:300])
        for addr, idx, idxs in r['data']['rows']:
            s = out.setdefault(addr, set())
            if idx:
                s.add(int(idx))
            if isinstance(idxs, list):
                s.update(int(x) for x in idxs if x)
            elif isinstance(idxs, str):
                s.update(int(x) for x in idxs.replace('[', ' ').replace(']', ' ').replace(',', ' ').split() if x.isdigit())
    return out


def lighter_window(account, w0, w1):
    """(volume_usd, pnl_usd) for one Lighter account between w0 and w1 (unix seconds)."""
    end = min(int(time.time()), w1)
    if end <= w0:
        return 0.0, 0.0
    url = f'{LIGHTER}/pnl?by=index&value={account}&resolution=1h&start_timestamp={w0}&end_timestamp={end}&count_back={(end - w0) // 3600 + 2}'
    for attempt in range(3):
        try:
            pts = json.loads(http(url, timeout=20)).get('pnl') or []
            break
        except Exception:
            if attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))
    pts = [p for p in pts if w0 <= p['timestamp'] <= end]
    if not pts:
        return 0.0, 0.0
    # A bucket stamped t holds the volume of the hour before t; trade_pnl is cumulative (includes open positions).
    base = pts[0]['trade_pnl'] if pts[0]['timestamp'] == w0 else 0.0
    return float(sum(p['volume'] for p in pts if p['timestamp'] > w0)), float(pts[-1]['trade_pnl'] - base)


def main():
    args = sys.argv[1:]
    w0, w1 = W0, W1
    if '--last-hours' in args:
        n = int(args[args.index('--last-hours') + 1])
        now = int(time.time())
        w1 = now - now % 3600 + 3600
        w0 = w1 - n * 3600

    if '--test-raw' in args:
        typed = [(a, '') for a in args[args.index('--test-raw') + 1].split(',')]
    else:
        try:
            token = secret('TYPEFORM_TOKEN', 'keeper-bl-typeform')
        except Exception:
            token = ''
        if not token:
            print('WARNING: no Typeform token yet, publishing an empty board')
        typed = typeform_entries(token) if token else []

    label, bad = {}, 0
    for text, _ in typed:  # oldest first: the first spelling a wallet used is the one shown
        raw = to_raw(text)
        if not raw:
            bad += 1
            continue
        label.setdefault(raw, mask(text.strip()))

    mb_key = secret('METABASE_API_KEY', 'keeper-bl-metabase')
    try:  # connection check, so a broken key shows up in the log even before anyone enters
        http(METABASE + '/api/user/current', headers={'x-api-key': mb_key}, timeout=20)
        print('metabase: ok')
    except Exception as e:
        print('metabase: FAILED', str(e)[:120])
    try:
        http(LIGHTER + '/account?by=index&value=1', timeout=20)
        print('lighter: ok')
    except Exception as e:
        print('lighter: FAILED', str(e)[:120])
    acc = accounts_for(set(label), mb_key) if label else {}
    jobs = [(raw, a) for raw, s in acc.items() for a in s]
    with ThreadPoolExecutor(max_workers=6) as ex:
        res = list(ex.map(lambda j: (j[0], lighter_window(j[1], w0, w1)), jobs))
    tot = {}
    for raw, (v, p) in res:
        t = tot.setdefault(raw, [0.0, 0.0])
        t[0] += v
        t[1] += p

    rows = [{'a': label[r], 'v': round(v, 2), 'p': round(p, 2)} for r, (v, p) in tot.items() if v > 0]
    rows.sort(key=lambda r: -r['v'])
    iso = lambda s: dt.datetime.fromtimestamp(s, dt.timezone.utc).isoformat().replace('+00:00', 'Z')
    board = {'u': iso(int(time.time())), 'w0': iso(w0), 'w1': iso(w1), 'n': len(label), 'k': len(acc), 'rows': rows}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, 'w') as f:
        json.dump(board, f, ensure_ascii=False, separators=(',', ':'))
    print(f"entries={len(typed)} wallets={len(label)} invalid={bad} with_perps={len(acc)} traded={len(rows)}")


if __name__ == '__main__':
    main()
