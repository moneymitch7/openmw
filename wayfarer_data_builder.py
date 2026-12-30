"""Wayfarer Data Builder: quest data for Wayfarer's Journal, made from the game's own files.

Reads an OpenMW profile (openmw.cfg: the data folders and the content list), then the content files themselves
(.esm/.esp/.omwaddon), and works out for each journal quest and stage what moves it on: who to talk to about what,
what to kill, what to get, where to go. Writes the questData folder in the same format as Quest Guider Lite's
Quest Data Builder (quests.yaml, questObjects.yaml, info.yaml), the parts Wayfarer's Journal reads; the journal
converts it in game.

Usage: wayfarer_data_builder [--config openmw.cfg] [--out folder]
"""

import argparse
import codecs
import difflib
import json
import os
import re
import struct
import sys
import time

VERSION = '0.7.13'

ITEM_TYPES = {b'ALCH', b'APPA', b'ARMO', b'BOOK', b'CLOT', b'INGR', b'LIGH', b'LOCK', b'MISC', b'PROB', b'REPA',
              b'WEAP'}
OBJECT_TYPES = ITEM_TYPES | {b'NPC_', b'CREA', b'CONT', b'ACTI', b'DOOR'}
HOLDER_TYPES = {b'NPC_', b'CREA', b'CONT'}
FIRST_PASS = OBJECT_TYPES | {b'DIAL', b'INFO', b'SCPT', b'TES3'}

OPS = {'==': 48, '=': 48, '!=': 49, '>': 50, '>=': 51, '<': 52, '<=': 53}


def log(*a):
    print(*a, flush=True)


# --------------------------------------------------------------------------------------------------------------------
# The profile

def documents_folder():
    """Windows' Documents folder, wherever it has been moved (OneDrive and so on)."""
    if os.name == 'nt':
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(260)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0:
                return buf.value
        except Exception:
            pass
    return os.path.join(os.path.expanduser('~'), 'Documents')


def default_config():
    home = os.path.expanduser('~')
    for p in (os.path.join(documents_folder(), 'My Games', 'OpenMW', 'openmw.cfg'),
              os.path.join(home, 'Documents', 'My Games', 'OpenMW', 'openmw.cfg'),
              os.path.join(home, '.config', 'openmw', 'openmw.cfg')):
        if os.path.isfile(p):
            return p
    return None


def read_config(path, remaps):
    data, content = [], []

    def unquote(v):
        v = v.strip()
        if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
            v = v[1:-1].replace('&&', '&').replace('&"', '"')
        return v

    def remap(p):
        p = p.replace('\\', '/')
        for src, dst in remaps:
            if p.lower().startswith(src.lower()):
                return dst + p[len(src):]
        return p

    with open(path, encoding='utf-8-sig', errors='replace') as f:
        for line in f:
            line = line.strip()
            if line.startswith('data='):
                data.append(remap(unquote(line[5:])))
            elif line.startswith('content='):
                content.append(unquote(line[8:]))
    return data, content


def find_files(data_dirs, names):
    """Content file name -> path, the last data folder that has it winning (as in OpenMW)."""
    wanted = {n.lower() for n in names}
    found = {}
    for d in data_dirs:
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        for e in entries:
            if e.lower() in wanted:
                found[e.lower()] = os.path.join(d, e)
    return found


# --------------------------------------------------------------------------------------------------------------------
# Reading the files

# The text encoding of the content files: openmw.cfg's "encoding=" (win1252 for English, win1250 for Central
# European, win1251 for Russian, gbk for Chinese), or --encoding.
ENCODINGS = {'win1250': 'cp1250', 'win1251': 'cp1251', 'win1252': 'cp1252', 'gbk': 'gbk', 'gb2312': 'gbk',
             'gb18030': 'gb18030', 'big5': 'big5', 'utf8': 'utf-8', 'utf-8': 'utf-8'}
TEXT_ENCODING = 'cp1252'


def set_encoding(name):
    global TEXT_ENCODING
    TEXT_ENCODING = ENCODINGS.get((name or '').strip().lower(), (name or 'cp1252').strip() or 'cp1252')
    try:
        codecs.lookup(TEXT_ENCODING)
    except LookupError:
        log(f'Unknown encoding "{name}", using win1252.')
        TEXT_ENCODING = 'cp1252'


def config_encoding(path):
    """openmw.cfg's encoding= line (the last one wins), or None."""
    enc = None
    try:
        with open(path, encoding='utf-8-sig', errors='replace') as f:
            for line in f:
                line = line.strip()
                if line.startswith('encoding='):
                    enc = line[9:].strip().strip('"')
    except OSError:
        pass
    return enc


def zstr(b):
    i = b.find(b'\0')
    if i >= 0:
        b = b[:i]
    return b.decode(TEXT_ENCODING, errors='replace')


def subrecords(data):
    i, n = 0, len(data)
    while i + 8 <= n:
        name = data[i:i + 4]
        size = struct.unpack_from('<I', data, i + 4)[0]
        yield name, data[i + 8:i + 8 + size]
        i += 8 + size


def records(path, wanted):
    with open(path, 'rb') as f:
        while True:
            head = f.read(16)
            if len(head) < 16:
                return
            name = head[:4]
            size, _, flags = struct.unpack('<III', head[4:])
            if name in wanted:
                yield name, flags, f.read(size)
            else:
                f.seek(size, 1)


def place_info(dial, iid, prev):
    """Where a dialogue line goes in the order the game searches its topic, as OpenMW orders them
    (components/esm3/infoorder.hpp): in place when its previous-link is unchanged, else just after that line, or at the
    end when that line isn't known; an empty previous-link puts it first."""
    order, prevs = dial['order'], dial['prev']
    if iid in prevs and prevs[iid] == prev:
        return
    if iid in prevs:
        order.remove(iid)
    prevs[iid] = prev
    if not prev:
        order.insert(0, iid)
    elif prev in prevs:
        order.insert(order.index(prev) + 1, iid)
    else:
        order.append(iid)


class World:
    def __init__(self):
        self.files = []           # lowercase names, in load order
        self.dials = {}           # dial id (lower) -> {type, name, infos: {info id: info}}
        self.scripts = {}         # script id (lower) -> text
        self.objects = {}         # object id (lower) -> {type, name, script}
        self.inventory = {}       # holder id (lower) -> {item id (lower): count}
        self.refs = {}            # (file index, ref index) -> (object id, cell, pos) or None (deleted)
        self.travel = {}          # npc or creature id (lower) -> [{'pos': (x, y, z), 'cell': interior name or None}]
        self.script_locals = {}   # script id (lower) -> its local variables (lower)
        self.doors = {}           # (file index, ref index) -> door ref: {src, dest, lock, key, obj} or None
        self.file_masters = {}    # file index -> the indexes of its masters

    # first pass: everything but the cells
    def read_records(self, index, path):
        masters = []
        current_dial = None
        for rtype, flags, data in records(path, FIRST_PASS):
            deleted = bool(flags & 0x20)
            if rtype == b'TES3':
                for sname, sdata in subrecords(data):
                    if sname == b'MAST':
                        masters.append(zstr(sdata).lower())
                # the files this one was made against, for telling which topics its lines can name
                self.file_masters[index] = {self.files.index(m) for m in masters if m in self.files}
                continue
            sub = list(subrecords(data))
            if rtype == b'DIAL':
                did, dtype = None, None
                for sname, sdata in sub:
                    if sname == b'NAME':
                        did = zstr(sdata)
                    elif sname == b'DATA' and sdata:
                        dtype = sdata[0]
                    elif sname == b'DELE':
                        deleted = True
                if did is None:
                    current_dial = None
                    continue
                key = did.lower()
                d = self.dials.get(key)
                if d is None:
                    # order: the info ids as the game searches them; prev: each one's previous-link (PNAM); files: the
                    # content files that have this topic (made it or changed it)
                    d = {'type': dtype, 'name': did, 'infos': {}, 'order': [], 'prev': {}, 'files': set()}
                    self.dials[key] = d
                elif dtype is not None:
                    d['type'] = dtype
                d['files'].add(index)
                current_dial = d
                continue
            if rtype == b'INFO':
                if current_dial is None:
                    continue
                info = {'conds': []}
                cond = None
                for sname, sdata in sub:
                    if sname == b'INAM':
                        info['id'] = zstr(sdata)
                    elif sname == b'DATA' and len(sdata) >= 12:
                        info['index'] = struct.unpack_from('<i', sdata, 4)[0]
                        info['rank'], info['gender'], info['pcrank'] = struct.unpack_from('<bbb', sdata, 8)
                    elif sname == b'PNAM':
                        info['prev'] = zstr(sdata)
                    elif sname == b'ONAM':
                        info['actor'] = zstr(sdata).lower()
                    elif sname == b'FNAM':
                        info['faction'] = zstr(sdata).lower()
                    elif sname == b'CNAM':
                        info['class'] = zstr(sdata).lower()
                    elif sname == b'RNAM':
                        info['race'] = zstr(sdata).lower()
                    elif sname == b'ANAM':
                        info['cell'] = zstr(sdata)
                    elif sname == b'DNAM':
                        info['pcfaction'] = zstr(sdata).lower()  # said only to a member of this faction
                    elif sname == b'NAME':
                        info['text'] = zstr(sdata)
                    elif sname == b'BNAM':
                        info['result'] = zstr(sdata)
                    elif sname == b'SCVR':
                        s = zstr(sdata)
                        cond = {'kind': s[1:2], 'func': s[2:4], 'op': s[4:5], 'name': s[5:]}
                        info['conds'].append(cond)
                    elif sname == b'INTV' and cond is not None and len(sdata) >= 4:
                        cond['value'] = struct.unpack_from('<i', sdata)[0]
                    elif sname == b'FLTV' and cond is not None and len(sdata) >= 4:
                        cond['value'] = struct.unpack_from('<f', sdata)[0]
                    elif sname == b'QSTN':
                        info['named'] = True
                    elif sname == b'QSTF':
                        info['finished'] = True
                    elif sname == b'DELE':
                        deleted = True
                iid = info.get('id')
                if not iid:
                    continue
                info['file'] = index
                place_info(current_dial, iid, info.get('prev') or '')
                if deleted:
                    current_dial['infos'].pop(iid, None)
                else:
                    current_dial['infos'][iid] = info
                continue
            if rtype == b'SCPT':
                sid, text, names = None, '', []
                for sname, sdata in sub:
                    if sname == b'SCHD':
                        sid = zstr(sdata[:32])
                    elif sname == b'SCTX':
                        text = sdata.decode(TEXT_ENCODING, errors='replace')
                    elif sname == b'SCVR':
                        names = [x.decode(TEXT_ENCODING, errors='replace').lower() for x in sdata.split(b'\0') if x]
                if sid:
                    if deleted:
                        self.scripts.pop(sid.lower(), None)
                        self.script_locals.pop(sid.lower(), None)
                    else:
                        self.scripts[sid.lower()] = text
                        self.script_locals[sid.lower()] = names
                continue
            # objects
            oid, name, script, inv = None, '', None, None
            who = {}  # an NPC's race, class, faction, rank and sex: whom a line is said by
            dests = []  # travel service: DODT (where you arrive), then DNAM (the interior, if not outside)
            for sname, sdata in sub:
                if sname == b'NAME':
                    oid = zstr(sdata)
                elif sname == b'FNAM':
                    name = zstr(sdata)
                elif sname == b'SCRI':
                    script = zstr(sdata).lower()
                elif sname == b'NPCO' and len(sdata) >= 36:
                    if inv is None:
                        inv = {}
                    count = struct.unpack_from('<i', sdata)[0]
                    item = zstr(sdata[4:36]).lower()
                    inv[item] = inv.get(item, 0) + abs(count)
                elif rtype == b'NPC_' and sname == b'RNAM':
                    who['race'] = zstr(sdata).lower()
                elif rtype == b'NPC_' and sname == b'CNAM':
                    who['class'] = zstr(sdata).lower()
                elif rtype == b'NPC_' and sname == b'ANAM':
                    who['faction'] = zstr(sdata).lower()
                elif rtype == b'NPC_' and sname == b'NPDT':
                    who['rank'] = sdata[46] if len(sdata) >= 52 else (sdata[4] if len(sdata) >= 12 else 0)
                elif rtype == b'NPC_' and sname == b'FLAG' and len(sdata) >= 4:
                    who['female'] = bool(struct.unpack_from('<I', sdata)[0] & 1)
                elif rtype == b'MISC' and sname == b'MCDT' and len(sdata) >= 12:
                    who['key'] = bool(struct.unpack_from('<i', sdata, 8)[0] & 1)  # a key (opens a door or chest)
                elif sname == b'DODT' and len(sdata) >= 12 and rtype in (b'NPC_', b'CREA'):
                    dests.append({'pos': struct.unpack_from('<fff', sdata), 'cell': None})
                elif sname == b'DNAM' and dests and rtype in (b'NPC_', b'CREA'):
                    dests[-1]['cell'] = zstr(sdata)
            if not oid:
                continue
            key = oid.lower()
            if deleted:
                self.objects.pop(key, None)
                self.inventory.pop(key, None)
                self.travel.pop(key, None)
                continue
            if rtype in (b'NPC_', b'CREA'):
                if dests:
                    self.travel[key] = dests
                else:
                    self.travel.pop(key, None)
            self.objects[key] = {'type': rtype.decode(), 'name': name, 'script': script}
            if who:
                self.objects[key].update(who)
            if rtype in HOLDER_TYPES:
                if inv:
                    self.inventory[key] = inv
                else:
                    self.inventory.pop(key, None)
        return masters

    # second pass: the placed objects in the cells, only for the ids wanted
    def read_cells(self, index, path, masters, wanted):
        mast_index = [self.files.index(m) if m in self.files else -1 for m in masters]
        for rtype, flags, data in records(path, {b'CELL'}):
            cell_name, interior, grid = '', False, None
            ref_key, ref_obj, ref_pos, ref_deleted = None, None, None, False
            door = None  # the ref's teleport, lock and key, when it is a door to another cell
            in_refs = False

            def flush():
                if ref_key is None:
                    return
                if ref_deleted or door is None:
                    if ref_key in self.doors:
                        self.doors[ref_key] = None
                else:
                    door['src'] = cell_name.lower() if interior else None
                    door['obj'] = ref_obj
                    # (where it stands, for the journal's map: an outside cell's doors without reading the cell in game)
                    door['pos'] = ref_pos
                    door['grid'] = None if interior else grid
                    door['town'] = '' if interior else cell_name
                    self.doors[ref_key] = door
                if ref_deleted:
                    if ref_key in self.refs:
                        self.refs[ref_key] = None
                    return
                if ref_obj is not None and ref_obj in wanted:
                    cell = cell_name if interior else grid
                    self.refs[ref_key] = (ref_obj, cell, ref_pos)
                elif ref_key in self.refs:
                    # overridden by another object, or one we don't need
                    self.refs[ref_key] = None

            for sname, sdata in subrecords(data):
                if not in_refs:
                    if sname == b'NAME':
                        cell_name = zstr(sdata)
                    elif sname == b'DATA' and len(sdata) >= 12:
                        cflags, gx, gy = struct.unpack_from('<Iii', sdata)
                        interior = bool(cflags & 1)
                        grid = (gx, gy)
                    elif sname == b'FRMR':
                        in_refs = True
                if in_refs:
                    if sname == b'FRMR':
                        flush()
                        raw = struct.unpack_from('<I', sdata)[0]
                        high, low = raw >> 24, raw & 0xFFFFFF
                        if high == 0:
                            f = index
                        else:
                            f = mast_index[high - 1] if high - 1 < len(mast_index) else -1
                        ref_key, ref_obj, ref_pos, ref_deleted = (f, low), None, None, False
                        door = None
                    elif sname == b'DODT':
                        door = {'dest': None, 'lock': 0, 'key': None}
                    elif sname == b'DNAM' and door is not None:
                        door['dest'] = zstr(sdata).lower()
                        door['destName'] = zstr(sdata)
                    elif sname == b'FLTV' and door is not None and len(sdata) >= 4:
                        door['lock'] = struct.unpack_from('<i', sdata)[0]
                    elif sname == b'KNAM' and door is not None:
                        door['key'] = zstr(sdata).lower()
                    elif sname == b'NAME':
                        ref_obj = zstr(sdata).lower()
                    elif sname == b'DATA' and len(sdata) >= 12:
                        ref_pos = struct.unpack_from('<fff', sdata)
                    elif sname == b'DELE':
                        ref_deleted = True
            flush()


# --------------------------------------------------------------------------------------------------------------------
# Working out the quests

def strip_comment(line):
    out, q = [], False
    for ch in line:
        if ch == '"':
            q = not q
        if ch == ';' and not q:
            break
        out.append(ch)
    return ''.join(out)


JOURNAL_RE = re.compile(r'(?:^|[\s>])(?:journal|setjournalindex)\s*,?\s*(?:"([^"]+)"|([^\s,"]+))\s*,?\s*(-?\d+)',
                        re.I)
ID = r'(?:"([^"]+)"|([\w\'\.\-]+))'
CMP = r'\s*(==|!=|>=|<=|>|<|=)\s*(-?[\d\.]+)'
COND_RES = [
    ('item', re.compile(r'(?:' + ID + r'\s*->\s*)?getitemcount\s*,?\s*' + ID + CMP, re.I)),
    ('dead', re.compile(r'getdeadcount\s*,?\s*' + ID + CMP, re.I)),
    ('cell', re.compile(r'getpccell\s*,?\s*"([^"]+)"(?:' + CMP + r')?', re.I)),
    ('journal', re.compile(r'getjournalindex\s*,?\s*' + ID + CMP, re.I)),
    ('dist', re.compile(r'(?:' + ID + r'\s*->\s*)?getdistance\s*,?\s*' + ID + CMP, re.I)),
    ('activate', re.compile(r'\bonactivate\b', re.I)),
    ('death', re.compile(r'\bondeath\b', re.I)),
]


def pick(a, b):
    return (a or b or '').strip()


def parse_conditions(text, owner):
    """Requirements from an if-condition of a script: [{type, variable, operator, value, object}]."""
    reqs = []
    for kind, rx in COND_RES:
        for m in rx.finditer(text):
            g = m.groups()
            if kind == 'item':
                subj = pick(g[0], g[1]).lower()
                item = pick(g[2], g[3]).lower()
                if subj in ('', 'player') and (subj == 'player' or owner is None):
                    reqs.append({'type': 'IX', 'variable': item, 'operator': OPS[g[4]], 'value': float(g[5]),
                                 'object': 'player'})
            elif kind == 'dead':
                reqs.append({'type': 'DX', 'variable': pick(g[0], g[1]).lower(), 'operator': OPS[g[2]],
                             'value': float(g[3])})
            elif kind == 'cell':
                op = OPS.get(g[1] or '==', 48)
                val = float(g[2]) if g[2] else 1.0
                if (op == 48 and val == 1) or (op == 49 and val == 0) or (op == 50 and val == 0):
                    reqs.append({'type': 'PCL', 'variable': g[0], 'operator': 48, 'value': 1.0})
            elif kind == 'journal':
                reqs.append({'type': 'JX', 'variable': pick(g[0], g[1]).lower(), 'operator': OPS[g[2]],
                             'value': float(g[3]), 'object': 'player'})
            elif kind == 'dist':
                subj = pick(g[0], g[1]).lower()
                arg = pick(g[2], g[3]).lower()
                op = OPS[g[4]]
                if op not in (52, 53):
                    continue
                target = None
                if subj in ('', ) and arg == 'player':
                    target = owner
                elif subj == 'player':
                    target = arg
                elif arg == 'player':
                    target = subj
                if target:
                    reqs.append({'type': 'DIS', 'variable': target, 'operator': op, 'value': float(g[5])})
            elif kind == 'activate' and owner:
                reqs.append({'type': 'DIS', 'variable': owner, 'operator': 52, 'value': 200.0, 'activate': True})
            elif kind == 'death' and owner:
                reqs.append({'type': 'DX', 'variable': owner, 'operator': 51, 'value': 1.0})
    if COUNTERS:
        for m in COUNTER_COND_RE.finditer(text):
            r = counter_requirement(pick(m.group(1), m.group(2)).lower(), OPS[m.group(3)], float(m.group(4)))
            if r:
                reqs.append(r)
    return reqs


# --------------------------------------------------------------------------------------------------------------------
# Counters: a global the scripts of people or creatures add one to as each of them dies (or is used), which a quest
# step then checks. Magical Missions Recharged's fleas each add one to FleaKills when squished, and Edwinna Elbert
# thanks you once it is 6 or more; Tamriel Rebuilt counts Falengar's gang, Bloodmoon the Skaal village's werewolves.
# The step is to kill (or use) them: CNT, with the count and the people or creatures that count.

COUNTERS = {}  # global (lower) -> {'how': 'kill' or 'use', 'targets': [object ids]}, worked out in build
MAX_TARGETS = 16
COUNTER_COND_RE = re.compile(r'(?<![\w>.])' + ID + CMP, re.I)
INC_RE = re.compile(r'^set\s+(\w+)\s+to\s+\(?\s*(\w+)\s*\+\s*1\s*\)?\s*$', re.I)
# globals of the game itself, which a script may add to for its own ends (one mod's death script moves the clock on)
ENGINE_GLOBALS = {'gamehour', 'day', 'month', 'year', 'dayspassed', 'timescale', 'pcrace', 'pcvampire',
                  'pcwerewolf', 'pcknownwerewolf', 'pchascrimegold', 'pchasgolddiscount', 'pchasturnin',
                  'crimegolddiscount', 'crimegoldturnin', 'chargenstate', 'werewolfclawmult', 'npcvoicedistance',
                  'vampclan', 'pcgold', 'random100', 'monthstorespawn'}
DEATH_WORDS = ('ondeath', 'getdead', 'gethealth', 'getdeadcount')


MAX_CARRIERS = 32


def find_counters(world, owners):
    """The globals counted up by people's and creatures' own scripts when they die (or are used): {global: {how,
    targets}}. Only an increment inside an if on the death (OnDeath, GetHealth) or on being used (OnActivate) counts:
    a slave's script that counts the freed, or one moving the clock on, says nothing about what to kill."""
    found = {}
    for sid, text in world.scripts.items():
        if '+' not in text:
            continue
        objs = [o for o in owners.get(sid) or [] if (world.objects.get(o) or {}).get('type') in ('NPC_', 'CREA')]
        if not objs:
            continue
        declared = {d.lower() for d in DECL_RE.findall(text)}
        stack = []
        for raw in text.splitlines():
            line = strip_comment(raw).strip()
            if not line:
                continue
            low = line.lower()
            if low.startswith('if') and (len(low) == 2 or not low[2].isalnum()):
                stack.append(low[2:])
                continue
            if low.startswith('elseif') and (len(low) == 6 or not low[6].isalnum()):
                if stack:
                    stack[-1] = low[6:]
                continue
            if low == 'else' or low.startswith('else ') or low.startswith('else;'):
                if stack:
                    stack[-1] = ''
                continue
            if low.startswith('endif'):
                if stack:
                    stack.pop()
                continue
            m = INC_RE.match(line)
            if not m or m.group(1).lower() != m.group(2).lower():
                continue
            g = m.group(1).lower()
            if g in declared or g in ENGINE_GLOBALS:
                continue
            ctx = ' '.join(stack)
            how = 'kill' if any(w in ctx for w in DEATH_WORDS) else 'use' if 'onactivate' in ctx else None
            if how:
                found.setdefault(g, {'kill': [], 'use': []})[how].extend(objs)
    out = {}
    for g, ways in found.items():
        how = 'kill' if ways['kill'] else 'use'
        targets = list(dict.fromkeys(ways[how]))
        out[g] = {'how': how, 'targets': targets[:MAX_TARGETS]}
    return out


def counter_requirement(var, op, value):
    """The step for a condition on a counter: CNT with the count it needs, or None when it isn't one or doesn't ask
    for a count to be reached (\"none killed yet\" is no step)."""
    c = COUNTERS.get(var)
    if not c or not ((op in (48, 51) and value >= 1) or (op == 50 and value >= 0)):
        return None
    return {'type': 'CNT', 'variable': var, 'operator': op, 'value': value, 'how': c['how'],
            'targets': list(c['targets'])}


def script_sources(text, owner):
    """(quest, stage, requirements) for each Journal / SetJournalIndex in a script, with the conditions of the ifs
    around it."""
    out = []
    stack = []
    for raw in text.splitlines():
        line = strip_comment(raw).strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith('if') and (len(low) == 2 or not low[2].isalnum()):
            stack.append(line[2:])
            continue
        if low.startswith('elseif') and (len(low) == 6 or not low[6].isalnum()):
            if stack:
                stack[-1] = line[6:]
            continue
        if low == 'else' or low.startswith('else ') or low.startswith('else;'):
            if stack:
                stack[-1] = ''
            continue
        if low.startswith('endif'):
            if stack:
                stack.pop()
            continue
        for m in JOURNAL_RE.finditer(line):
            quest = pick(m.group(1), m.group(2)).lower()
            stage = int(m.group(3))
            reqs = []
            for c in stack:
                reqs.extend(parse_conditions(c, owner))
            out.append((quest, stage, reqs))
    return out


def _journal_outright(text):
    """Whether every Journal line of a script is outside any if, with no return before it: written as soon as the
    script runs (not once the player has left a house: Tamriel Rebuilt's Ruma Soanix)."""
    depth, seen = 0, False
    for raw in text.splitlines():
        low = strip_comment(raw).strip().lower()
        if low.startswith('if') and (len(low) == 2 or not low[2].isalnum()):
            depth += 1
        elif low.startswith('endif'):
            depth = max(0, depth - 1)
        elif low == 'return' or low.startswith('return '):
            if not seen:
                return False
        elif JOURNAL_RE.search(low):
            if depth:
                return False
            seen = True
    return seen


def script_starts(text, owner):
    """(started script, requirements) for each StartScript in a script, with the conditions of the ifs around it."""
    out = []
    stack = []
    for raw in text.splitlines():
        line = strip_comment(raw).strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith('if') and (len(low) == 2 or not low[2].isalnum()):
            stack.append(line[2:])
            continue
        if low.startswith('elseif') and (len(low) == 6 or not low[6].isalnum()):
            if stack:
                stack[-1] = line[6:]
            continue
        if low == 'else' or low.startswith('else ') or low.startswith('else;'):
            if stack:
                stack[-1] = ''
            continue
        if low.startswith('endif'):
            if stack:
                stack.pop()
            continue
        for m in START_RE.finditer(line):
            reqs = []
            for c in stack:
                reqs.extend(parse_conditions(c, owner))
            out.append((pick(m.group(1), m.group(2)).lower(), reqs, [c for c in stack if c]))
    return out


_BARE_CMP = re.compile(r'^\s*\(?\s*"?([A-Za-z_]\w*)"?\s*(==|>=|>|=)\s*(\d+)\s*\)?\s*$')


ACTOR_NAMES = {}  # object id -> its name, for _met_in_passing
TALK_SET_RE = re.compile(r'\bset\s+(?:(?:"[^"]+"|[\w\'\-]+)\s*\.\s*)?(\w+)\s+to\b', re.I)
SET_RE = re.compile(r'^set\s+(?:"([^"]+)"|([\w\'\-]+))(?:\s*\.\s*(\w+))?\s+to\s+(-?[\d\.]+)\s*$', re.I)
DECL_RE = re.compile(r'^\s*(?:short|long|float)\s+(\w+)', re.I | re.M)
SELF_ITEM_RE = re.compile(r'(?<![>\w])getitemcount\s*,?\s*' + ID + CMP, re.I)


def script_setters(text):
    """(target: who owns the variable, None for the script's own or a global; variable; value; the if-conditions
    around it) for each "Set [target.]variable to number" in a script."""
    out = []
    stack = []
    for raw in text.splitlines():
        line = strip_comment(raw).strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith('if') and (len(low) == 2 or not low[2].isalnum()):
            stack.append(line[2:])
            continue
        if low.startswith('elseif') and (len(low) == 6 or not low[6].isalnum()):
            if stack:
                stack[-1] = line[6:]
            continue
        if low == 'else' or low.startswith('else ') or low.startswith('else;'):
            if stack:
                stack[-1] = ''
            continue
        if low.startswith('endif'):
            if stack:
                stack.pop()
            continue
        m = SET_RE.match(line)
        if m:
            first = pick(m.group(1), m.group(2))
            if m.group(3):
                target, var = first.lower(), m.group(3).lower()
            else:
                target, var = None, first.lower()
            out.append((target, var, float(m.group(4)), list(stack)))
    return out


def _compare(a, op, b):
    return {48: a == b, 49: a != b, 50: a > b, 51: a >= b, 52: a < b, 53: a <= b}.get(op, False)


def variable_setters(world, owners):
    """[variable] = [(script, target, value, conditions, declared here)]: who sets each variable, from the scripts."""
    index = {}
    for sid, text in world.scripts.items():
        low = text.lower()
        if 'set' not in low or ' to ' not in low:
            continue
        declared = {d.lower() for d in DECL_RE.findall(text)}
        for target, var, value, conds in script_setters(text):
            index.setdefault(var, []).append((sid, target, value, conds, var in declared))
    return index


def resolve_variable(world, owners, setters, req, speaker=None):
    """What the player does to give a variable the value a reply needs, as requirements, or None if it can't be told.
    Only when one object's script sets it (Galbedir's desk; not "a Redoran councillor was killed", which every
    councillor's death sets). On a container, while an item is in it: "put the item in it" (PUT: the fake soul gem in
    Galbedir's desk). Otherwise the script's conditions (an item the player has, a place, someone dead: never the one
    speaking), else having the object (an item) or being at it."""
    var, owner = req['variable'], req.get('owner')
    found = []  # (object, conditions)
    for sid, target, value, conds, declared in setters.get(var, []):
        if not _compare(value, req['operator'], req['value']):
            continue
        objs = owners.get(sid) or []
        if owner:
            # the speaker's own variable: set from another object's script ("ajira".gemInDesk), or the speaker's own
            if target == owner:
                pass
            elif target is None and owner in objs:
                objs = [owner]
            else:
                continue
        elif target is not None or declared:
            continue  # a global is set without a target, by a script that doesn't declare it
        found.extend((obj, conds) for obj in objs)
    if len({obj for obj, _ in found}) != 1:
        return None
    obj, conds = found[0]
    o = world.objects.get(obj) or {}
    if o.get('type') == 'CONT':
        for c in conds:
            m = SELF_ITEM_RE.search(c)
            if m:
                item = pick(m.group(1), m.group(2)).lower()
                op, n = OPS[m.group(3)], float(m.group(4))
                if (op == 50 and n >= 0) or (op in (48, 51) and n >= 1):
                    return [{'type': 'PUT', 'operator': 48, 'value': 1.0, 'variable': obj, 'item': item}]
    reqs = []
    for c in conds:
        reqs.extend(r for r in parse_conditions(c, obj)
                    if r['type'] != 'JX' and not (r['type'] == 'DX' and r['variable'] in (speaker, owner)))
    if obj not in (owner, speaker) and not any(r['type'] in ('DIS', 'DX', 'IX', 'PCL') for r in reqs):
        if (o.get('type') or '').encode() in ITEM_TYPES:
            # an item's own script (wearing Bal Molagmer's glove, reading the treasury report): have it
            reqs.append({'type': 'IX', 'variable': obj, 'operator': 51, 'value': 1.0, 'object': 'player'})
        else:
            reqs.append({'type': 'DIS', 'variable': obj, 'operator': 52, 'value': 300.0})
    return reqs or None


CHOICE_LINE_RE = re.compile(r'(?:^|[\s;>])choice\b([^\r\n]*)', re.IGNORECASE)
CHOICE_NUM_RE = re.compile(r'"[^"]*"\s*,?\s*(-?\d+)')


def _choice_of(info):
    for c in info['conds']:
        if c['kind'] == '1' and c['func'] == '50':
            return int(c.get('value', 0))
    return None


def choice_paths(dial):
    """For each response given as an answer (a "Choice" condition), the answers that lead to it back up the
    conversation: {(the response that asked, the answer number), ...}. Asked by a response of the same speaker (or
    of anyone) on the same topic. Worked out once per topic."""
    paths = dial.get('_paths')
    if paths is not None:
        return paths
    offers = {}
    for iid, info in dial['infos'].items():
        for m in CHOICE_LINE_RE.finditer(info.get('result') or ''):
            for n in CHOICE_NUM_RE.findall(m.group(1)):
                offers.setdefault((info.get('actor') or '', int(n)), []).append(iid)
    paths = {}
    direct_askers = {}

    def path(iid, depth):
        if iid in paths:
            return paths[iid]
        paths[iid] = frozenset()
        info = dial['infos'][iid]
        n = _choice_of(info)
        if n is None or depth > 16:
            return paths[iid]
        actor = info.get('actor') or ''
        askers = offers.get((actor, n)) or (offers.get(('', n)) if actor else None) or []
        direct_askers[iid] = [a for a in askers if a != iid]
        out = set()
        for asker in askers:
            if asker != iid:
                out.add((asker, n))
                out |= path(asker, depth + 1)
        paths[iid] = frozenset(out)
        return paths[iid]

    for iid in dial['infos']:
        path(iid, 0)
    dial['_paths'] = paths
    dial['_askers'] = direct_askers
    return paths


ADDTOPIC_RE = re.compile(r'(?:^|[\s;>])addtopic\s*,?\s*(?:"([^"]+)"|(\S+))', re.I)


def topic_gates(world):
    """Topics only a script gives you, alongside moving a quest on: {topic (lower): (quest, stage)}. Asking about
    "attacked while sleeping" needs the topic, which the Sleepers' script gives you when they attack you in bed, as it
    sets Sleepers Awake to 3; until then Caius Cosades can't be asked (and once the Sixth House base is cleared the
    attacks stop). Not a topic a response gives you or names (you learn those in conversation), nor one given with no
    quest moved on beside it, or with different quests."""
    gates = getattr(world, '_topic_gates', None)
    if gates is not None:
        return gates
    talked = set()  # topics conversations give: named in what's said, or added by a response
    words = []
    for d in world.dials.values():
        for i in d['infos'].values():
            words.append((i.get('text') or '').lower())
            for m in ADDTOPIC_RE.finditer(i.get('result') or ''):
                talked.add(pick(m.group(1), m.group(2)).lower())
    said = '\n'.join(words)
    found = {}
    for text in world.scripts.values():
        lines = _code_lines(text).splitlines()
        if sum(1 for line in lines if ADDTOPIC_RE.search(line)) > 40:
            continue  # (a test script that gives you every topic there is: Tamriel Rebuilt's T_ScTest_TopicStr)
        for k, line in enumerate(lines):
            for m in ADDTOPIC_RE.finditer(line):
                topic = pick(m.group(1), m.group(2)).lower()
                # the journal lines of the same block (up to the if, else or endif around it)
                beside = []
                for step in (-1, 1):
                    j = k + step
                    while 0 <= j < len(lines) and not BLOCK_RE.match(lines[j]):
                        beside.extend(result_stages(lines[j]))
                        j += step
                found.setdefault(topic, []).append(beside)
    gates = {}
    for topic, ways in found.items():
        if topic in talked or topic in said:
            continue
        quests = {q for beside in ways for q, _ in beside}
        if len(quests) != 1 or not all(beside for beside in ways):
            continue
        q = quests.pop()
        gates[topic] = (q, min(n for beside in ways for _, n in beside))
    world._topic_gates = gates
    return gates


def info_requirements(world, dial, info):
    """A dialogue response's requirements: who says it, about what, and its conditions."""
    reqs = []
    topic = '#dia: ' + dial['name']  # the topic as the game writes it ("Galasa Uvayn")
    reqs.append({'type': 'DIA', 'operator': 48, 'variable': topic})
    for c in info['conds']:
        kind, name, op = c['kind'], c['name'].lower(), c.get('op') or '0'
        opn = ord(op) if '0' <= op <= '5' else 48
        val = float(c.get('value', 0))
        if kind == '4':
            reqs.append({'type': 'JX', 'operator': opn, 'value': val, 'variable': name, 'object': 'player'})
        elif kind == '5':
            reqs.append({'type': 'IX', 'operator': opn, 'value': val, 'variable': name, 'object': 'player'})
        elif kind == '6':
            reqs.append({'type': 'DX', 'operator': opn, 'value': val, 'variable': name})
        elif kind == '2' or (kind == '3' and info.get('actor')):
            # a variable: a global, or one of the speaker's own (Ajira's gemInDesk, which Galbedir's desk sets while the
            # fake soul gem is in it). Worked out later into what the player does to set it (resolve_variables).
            reqs.append({'type': 'VAR', 'operator': opn, 'value': val, 'variable': name,
                         'owner': info['actor'] if kind == '3' else None})
    if dial.get('type') != 4 and info.get('actor') and (info.get('index') or 0) > 0:
        # the disposition the speaker must have towards you (Master Neloth gives his vote for Hortator at 70; below it
        # he turns you away)
        reqs.append({'type': 'DISP', 'operator': 51, 'value': float(info['index']), 'variable': info['actor']})
    for c in info['conds']:
        # the player's sex: PC Sex (0 male, 1 female), or Same Sex as the speaker (Mistress Dratha hears out women;
        # a man has to plead)
        if c['kind'] != '1' or c['func'] not in ('38', '44') or (c.get('op') or '0') not in '01':
            continue
        v = int(c.get('value', 0))
        if c['func'] == '38':
            female = v == 1
        else:
            sp = world.objects.get(info.get('actor') or '') or {}
            if 'female' not in sp:
                continue
            female = sp['female'] if v == 1 else not sp['female']
        if (c.get('op') or '0') == '1':
            female = not female
        reqs.append({'type': 'SEX', 'operator': 48, 'value': 1.0 if female else 0.0})
    pcf = info.get('pcfaction')
    if pcf and pcf != 'ffff':
        # only for a member of a faction (Hlaren Ramoran names a Redoran his Hortator outright; an outsider is told he
        # needs Athyn Sarethi's word first): a route of its own, not the way on for everyone
        reqs.append({'type': 'PFX', 'operator': 48, 'variable': pcf})
        if info.get('pcrank', -1) >= 0:
            # and only from a rank on (the Archmagister of House Telvanni is Hortator without the votes)
            reqs.append({'type': 'PRANK', 'operator': 51, 'value': float(info['pcrank']), 'variable': pcf})
    act = None
    if info.get('actor'):
        act = {'type': 'ACT', 'operator': 48, 'variable': topic, 'object': info['actor']}
        reqs.append(act)
    else:
        # Said by anyone who fits: a guard in the Redoran Prison Cells, a bookseller in Vivec, any member of a faction.
        # The step is to ask someone like that, wherever the response says (a cell, or the start of one's name).
        who = {}
        for key in ('cell', 'class', 'faction', 'race'):
            v = info.get(key)
            if v and v.lower() != 'ffff':
                who[key] = v
        if who:
            ask = {'type': 'ASK', 'operator': 48, 'variable': topic}
            ask.update(who)
            reqs.append(ask)
    gate = topic_gates(world).get(dial['name'].lower()) if dial.get('type') == 0 else None
    if gate and not any(r.get('type') == 'JX' and r['variable'] == gate[0] for r in reqs):
        # a topic only a script gives you as it moves a quest on: asked once that quest has got there
        reqs.append({'type': 'JX', 'operator': 51, 'value': float(gate[1]), 'variable': gate[0], 'object': 'player'})
    for c in info['conds']:
        if c['kind'] == '1' and c['func'] == '50' and act is not None:
            act['choice'] = int(c.get('value', 0))  # an answer to a question the speaker asked ("Choice")
            p = choice_paths(dial).get(info.get('id'))
            if p:
                act['path'] = sorted(p)  # (worked with while linking stages; not written out)
                # the journal stages the questions along the way are asked at: Caius Cosades asks again "Are you
                # ready to give me the package?" at Report to Caius Cosades 11, once you've said no (not written out)
                act['askedAt'] = sorted({(c['name'].lower(), c.get('op') or '0', float(c.get('value', 0)))
                                         for iid, _ in p for c in dial['infos'].get(iid, {}).get('conds', [])
                                         if c['kind'] == '4'})
                if _closes_topic(dial, info):
                    act['closes'] = True  # (not written out)
                got = _askers_items(dial, info, p, reqs)
                # (the stages of its own quest its questions are asked at: kept aside, see link_stages)
                floor = [r for r in got if r.get('inherited')]
                if floor:
                    act['floor'] = floor
                reqs.extend(r for r in got if not r.get('inherited'))
                # (and the disposition the question needs, when it needs more than the answer: Mistress Dratha only
                # lets a man plead at 80)
                need = _askers_disposition(dial, info)
                own = max([r['value'] for r in reqs if r.get('type') == 'DISP'] or [0.0])
                if info.get('actor') and need > own:
                    reqs[:] = [r for r in reqs if r.get('type') != 'DISP']
                    reqs.append({'type': 'DISP', 'operator': 51, 'value': float(need), 'variable': info['actor']})
    return reqs


def _askers_disposition(dial, info, depth=0):
    """The least disposition any of the questions leading to an answer needs (each the most of its own and its own
    questions'), 0 when one needs none."""
    memo = dial.setdefault('_askdisp', {})
    key = info.get('id')
    if key in memo:
        return memo[key]
    memo[key] = 0  # (while working it out: a question that leads back to itself)
    choice_paths(dial)
    askers = [dial['infos'][i] for i in dial['_askers'].get(key) or [] if i in dial['infos']]
    if not askers or depth > 8:
        return 0
    best = None
    for a in askers:
        n = max(a.get('index') or 0, _askers_disposition(dial, a, depth + 1) if _choice_of(a) is not None else 0)
        best = n if best is None else min(best, n)
    memo[key] = best or 0
    return memo[key]


def _closes_topic(dial, info):
    """Whether an answer ends its question for good: its result sets a global that another response of the speaker
    on the same topic, needing nothing but that, says from then on. Morrowind Extended Cut's Hlireni Indavel, given
    a dance (or a threat, or Sheogorath's word), sets CS_AldDaedrothSafe and only says "Your friends will be safe here"
    after that, so her other answers to "Player of the Game" can no longer follow."""
    sets = {var: value for target, var, value, _ in script_setters(info.get('result') or '') if target is None}
    if not sets:
        return False
    actor = info.get('actor')
    for iid, other in dial['infos'].items():
        if other is info or other.get('actor') != actor or _choice_of(other) is not None or not other['conds']:
            continue
        if all(c['kind'] == '2' and c['name'].lower() in sets
               and _compare(sets[c['name'].lower()], ord(c.get('op') or '0'), float(c.get('value', 0)))
               for c in other['conds']):
            return True
    return False


def _earlier_stage(got, floor):
    """Whether a way of asking (its journal conditions) belongs before the stages the answer needs: it needs a quest
    the answer checks at a lower stage only (Journal X >= 5, where the answer needs X >= 10)."""
    for kind, name, op, val in got:
        if kind == '4' and name in floor and op in ('0', '2', '3') and val < floor[name]:
            return True
    return False


PLAYER_ITEM_RE = re.compile(r'\bplayer\s*->\s*getitemcount\s*,?\s*' + ID + CMP, re.I)
BLOCK_RE = re.compile(r'^\s*(if|elseif|else|endif)\b(.*)$', re.I)
CMP_CODES = {'==': '0', '=': '0', '!=': '1', '>': '2', '>=': '3', '<': '4', '<=': '5'}


def choice_gates(result, n):
    """The items a response's own script wants the player carrying before it offers answer n: Brogna gra-Uzuk offers
    "[Give her the jerky.]" only inside `if ( player->GetItemCount "ingred_scrib_jerky_01" >= 1 )`. {('5', item, op,
    count)}; nothing for a condition on anything else, and nothing in an else (what it's without, not with)."""
    out = set()
    stack = []  # per open block: its item conditions (none for an else)
    for line in _code_lines(result).splitlines():
        m = BLOCK_RE.match(line)
        if m:
            word = m.group(1).lower()
            if word in ('if', 'elseif'):
                if word == 'elseif' and stack:
                    stack.pop()
                got = set()
                for im in PLAYER_ITEM_RE.finditer(m.group(2)):
                    got.add(('5', pick(im.group(1), im.group(2)).lower(), CMP_CODES.get(im.group(3), '0'),
                             float(im.group(4))))
                stack.append(got)
            elif word == 'else':
                if stack:
                    stack.pop()
                stack.append(set())
            elif stack:
                stack.pop()
            continue
        for cm in CHOICE_LINE_RE.finditer(line):
            if n in {int(x) for x in CHOICE_NUM_RE.findall(cm.group(1))}:
                for got in stack:
                    out |= got
    return out


def _answered_before(dial, info, n, got):
    """Whether, asked in the state got (the journal stages the question was asked at), a response before info in the
    topic gives answer n instead: one of the same speaker, needing only answer n and journal stages that got settles."""
    stages = {c[1]: c[3] for c in got if c[0] == '4' and c[2] == '0'}
    actor = info.get('actor')
    for iid in dial.get('order') or []:
        other = dial['infos'].get(iid)
        if other is None:
            continue
        if other is info:
            return False
        if other.get('actor') != actor or _choice_of(other) != n:
            continue
        ok = True
        for c in other['conds']:
            if c['kind'] == '1' and c['func'] == '50':
                continue
            q = c['name'].lower()
            if c['kind'] != '4' or q not in stages or not _compare(stages[q], ord(c.get('op') or '0'),
                                                                   float(c.get('value', 0))):
                ok = False
                break
        if ok:
            return True
    return False


def _askers_items(dial, info, path, reqs):
    """What an answer's question asked of the player: the items to carry, the people to have killed and the journal
    stages to have reached.
    Uvoo Llaren asks "Will you hand it over?" only to someone carrying the Hair Shirt of St. Aralor; Gilvas Barelo
    asks about the Apographa only once Mehra Milo has sent you (Mehra Milo and the Lost Prophecies at 20 or more),
    and the answers that set the stage don't repeat the condition. Back up the conversation, through any "Continue"
    between (Liternabi takes her amulet, then three "Continue"s later the answer that sets the stage): those every way
    of asking requires (and the answer doesn't already)."""
    choice_paths(dial)
    askers_of = dial.get('_askers') or {}
    # the answer's own "has reached" stages: a way of asking it from before these doesn't lead to it
    floor = {c['name'].lower(): float(c.get('value', 0)) for c in info['conds']
             if c['kind'] == '4' and (c.get('op') or '0') in ('0', '2', '3')}
    memo = dial.setdefault('_asked_items', {}).setdefault(info.get('id'), {})

    def conds(i):
        return {(c['kind'], c['name'].lower(), c.get('op') or '0', float(c.get('value', 0)))
                for c in i['conds'] if c['kind'] in ('4', '5', '6')}

    def asked(iid, depth):
        if iid in memo:
            return memo[iid]
        memo[iid] = set()  # (a conversation going round in a circle asks for nothing more)
        askers = [a for a in askers_of.get(iid, []) if a in dial['infos']]
        if not askers or depth > 16:
            return memo[iid]
        ways = []
        n = _choice_of(dial['infos'][iid])
        for a in askers:
            got = conds(dial['infos'][a]) | asked(a, depth + 1)
            if n is not None:
                got |= choice_gates(dial['infos'][a].get('result'), n)
            # a question that moves a quest on itself (Journal X 20, then the choice): by the answer, X is at 20,
            # whatever it had to be for the question to be asked
            for q, stage in result_stages(dial['infos'][a].get('result') or ''):
                got = {c for c in got if not (c[0] == '4' and c[1] == q)} | {('4', q, '0', float(stage))}
            if n is not None and _answered_before(dial, dial['infos'][iid], n, got):
                # (an answer earlier in the topic takes it at that stage: Brogna gra-Uzuk's "[Give her the guar milk]"
                # is answer 1 too, and at The Very Hungry Orc 20 her line for 20 says it, not the jerky's)
                continue
            ways.append(got)
        # A question from an earlier stage's conversation that happens to use the same answer number: Sul-Matuul's
        # "Kogoruhn" (Third trial at 5, "Continue" 2) and his riddle (at 10, once you bring the three tokens, also
        # "Continue" 2). The answer that needs the quest at 10 can't follow the one asked at 5, so that way doesn't
        # count, or its lack of the tokens would hide them.
        later = [g for g in ways if not _earlier_stage(g, floor)]
        out = None
        for got in (later or ways):
            out = got if out is None else out & got
        memo[iid] = out or set()
        return memo[iid]

    have = {(r['type'], r['variable'], r['operator'], r['value']) for r in reqs if r.get('type') in ('IX', 'JX', 'DX')}
    out = []
    # journal conditions only where the answer has its own on that quest, which the question's make stricter (Gilvas
    # Barelo's answer checks the quest has begun, his question that Mehra Milo has sent you): taking them for answers
    # without any made far-reaching changes, often for the worse
    mine = {r['variable'] for r in reqs if r.get('type') == 'JX'}
    # And on the quests the answer itself moves on: the stage of it every way of asking is at (Staunch-Roots asks "Do
    # you have any books for me?" at Slave Rising 10 on, and the answer three books later, which sets 25, names no
    # stage, so 25 wasn't taken to follow 10, and freeing him, which does, was the step shown instead)
    # (only "it has got that far": not "not yet at 25", which holds from the start and made the answer seem to follow
    # every stage before it; nor "at 30", which is a question that moves the quest on itself, asked from earlier
    # stages, and made Dratha's answer seem to follow only her refusal)
    # (and "not yet at 112" beside "at 102 on": Rabinna asks "I will help you" or not between the two, so leaving her
    # to find her own way doesn't follow having agreed)
    moved = {q for q, _ in result_stages(info.get('result') or '')} - mine
    every = asked(info.get('id'), 0)
    floors = {name for kind, name, op, _ in every if kind == '4' and name in moved and op in ('2', '3')}
    for kind, name, op, val in sorted(every):
        if kind == '4' and name not in mine and not (name in floors and op in ('2', '3', '4', '5')):
            continue
        opn = ord(op) if '0' <= op <= '5' else 48
        t = {'5': 'IX', '6': 'DX'}.get(kind, 'JX')
        if t == 'DX':
            # someone the question needs dead (Kaushad asks "So you killed the vampire Calvario?" before the answer
            # that names you Nerevarine): the step is to kill them first
            # (only a death the question needs, not one it rules out: "while he's still alive" is no step)
            needs = (opn in (48, 51) and val >= 1) or (opn == 50 and val >= 0)
            if needs and (t, name, opn, val) not in have:
                out.append({'type': 'DX', 'operator': opn, 'value': val, 'variable': name})
            continue
        if (t, name, opn, val) not in have:
            # 'asked': the step's own item, not another route's (see direct); not written out
            out.append({'type': t, 'operator': opn, 'value': val, 'variable': name, 'object': 'player',
                        'asked': True, **({'inherited': True} if t == 'JX' and name in floors else {})})
    return out


GIVE_RE = re.compile(r'\bplayer\s*->\s*additem\s*,?\s*' + ID, re.I)


def note_given(quests, result):
    """Items a result gives the player along with moving a quest on: {item: the earliest stage}, kept on the quest.
    The captain gives you the package for Caius Cosades as the quest begins; a later step that wants you carrying it
    (LDM - Context Matters has Bacola Closcius tell you where Caius lives only then) waits on nothing else."""
    items = [pick(a, b).lower() for a, b in GIVE_RE.findall(result or '')]
    if not items:
        return
    for quest, stage in result_stages(result):
        q = quests.get(quest)
        if q is not None:
            given = q.setdefault('given', {})
            for item in items:
                given[item] = min(stage, given.get(item, stage))


def result_stages(result):
    for m in JOURNAL_RE.finditer(result or ''):
        yield pick(m.group(1), m.group(2)).lower(), int(m.group(3))


def _watched_ending(st, quest):
    """A stage that ends the quest when a script sees it happen, at any point of a stretch of it rather than at one
    stage: Nerile Andaren's death, watched for from the moment the Crimson Plague begins until it is over. Like a
    death, it isn't the step the quest is waiting on."""
    if not (st.get('finished') and st['requirements']):
        return False
    for blk in st['requirements']:
        if not any(r.get('type') == 'SCR' for r in blk) or any(
                r.get('type') in ('ACT', 'ASK', 'PCL', 'IX', 'PUT', 'DIA') for r in blk):
            return False
        own = [r.get('operator') for r in blk if r.get('type') == 'JX' and r.get('variable') == quest]
        if 48 in own or not any(op in (52, 53) for op in own):
            return False
    return True


def holds(cond_reqs, quest, stage):
    """Do the JX conditions on `quest` hold when it is at `stage`? None when there are none."""
    seen = False
    for r in cond_reqs:
        if r.get('type') != 'JX' or r.get('variable') != quest:
            continue
        seen = True
        v, op = r['value'], r['operator']
        ok = {48: stage == v, 49: stage != v, 50: stage > v, 51: stage >= v, 52: stage < v, 53: stage <= v}.get(op, True)
        if not ok:
            return False
    return True if seen else None


def _actors(block):
    out = []
    for r in block:
        if r.get('type') == 'ACT':
            out.append((r.get('object') or '').lower())
        elif r.get('type') in ('DX', 'DIS'):
            out.append((r.get('variable') or '').lower())
    return out


def drop_untold_routes(quests):
    """A way to a stage that waits on a variable of the speaker's that nothing tellable sets isn't shown beside one that
    can be: LGNPC Pax Redoran's Yngling Half-Troll moves "Hlaalu Hortator" on once the three blighted rats in his
    basement are dead, or once they have all been cured (his gameRatsCured, which each rat's script adds to). Without
    the cure the second way had no step left but "ask him about Hlaalu Hortator", shown from the moment he gave you the
    key. Kept, without the wait, when there is no other way."""
    for q in quests.values():
        for st in q['stages'].values():
            blocks = st['requirements']
            told = [b for b in blocks if not any(r.get('type') == 'UNTOLD' for r in b)]
            if told and len(told) < len(blocks):
                blocks[:] = told
            for b in blocks:
                b[:] = [r for r in b if r.get('type') != 'UNTOLD']


def drop_other_quests_deaths(quests):
    """A script's way to a stage that waits on someone of another quest being dead is a condition, not a step: a
    mod's Tarancur turns up for "Recruit or Kill Llarar Bereloth" once Manwe of "Manwe's Dues" is dead, and the
    journal said to kill Manwe. Such a death is left out when the stage has other ways to it and nobody else in the
    quest names that person; a quest whose only way on is someone's death keeps it."""
    refs = {}
    for qid, q in quests.items():
        names = {}
        for st in q['stages'].values():
            for block in st['requirements']:
                for name in _actors(block):
                    names[name] = names.get(name, 0) + 1
        refs[qid] = names
    for qid, q in quests.items():
        for st in q['stages'].values():
            if len(st['requirements']) < 2:
                continue
            for block in st['requirements']:
                if not any(r.get('type') == 'SCR' for r in block):
                    continue
                own = _actors(block)
                keep = []
                for r in block:
                    name = (r.get('variable') or '').lower()
                    if r.get('type') == 'DX' and refs[qid].get(name, 0) - own.count(name) <= 0 and any(
                            name in refs[other] for other in refs if other != qid):
                        continue
                    keep.append(r)
                block[:] = keep


FOLLOW_RE = re.compile(r'\b(?:aifollow|getcurrentaipackage|getaipackagedone)\b', re.I)


def merge_escorts(quests, world):
    """Someone who follows you somewhere: their own follow script sets the stage once they have arrived, or once you
    are in the place with them (Sinnammu Mirpal's, taking her to the Inner Shrine of Ald Daedroth). Read apart, those
    were "be near Sinnammu" or "go to the Inner Shrine", either one; it is one step, to bring her there. A script on
    someone runs only while they are near, so the place's way needs them along: the person joins it, and the way that
    is only being near them goes."""
    for q in quests.values():
        for st in q['stages'].values():
            blocks = st['requirements']
            if len(blocks) < 2:
                continue
            for blk in list(blocks):
                if len(blk) != 2 or blk[0].get('type') != 'SCR' or blk[1].get('type') != 'DIS':
                    continue
                sid, who = blk[0].get('script'), (blk[1].get('variable') or '').lower()
                if who not in (blk[0].get('by') or []) or not FOLLOW_RE.search(world.scripts.get(sid) or ''):
                    continue
                places = [b for b in blocks if b is not blk and b and b[0].get('type') == 'SCR'
                          and b[0].get('script') == sid and any(r.get('type') == 'PCL' for r in b)
                          and not any(r.get('type') in ('DIS', 'DX') for r in b)]
                if not places:
                    continue
                for b in places:
                    b.append(dict(blk[1]))
                blocks.remove(blk)


_IF_RE = re.compile(r'^\s*(if|elseif)\b(.*)$', re.I)
_JOURNAL_IS = re.compile(r'getjournalindex\s*,?\s*' + ID + r'\s*(==|>=|=)\s*(\d+)', re.I)


def given_at(world):
    """(quest, stage, item) for each item a script hands you (player->AddItem) inside an if that wants a quest at a
    stage (GetJournalIndex == or >=): the ash statue of Sunder in Cutting Room Floor's Dagoth Unholy Trinity gives
    the real Sunder once The Citadels of the Sixth House is at the false Sunder (20)."""
    out = set()
    for text in world.scripts.values():
        low = text.lower()
        if 'additem' not in low or 'getjournalindex' not in low:
            continue
        conds = []
        for raw in text.splitlines():
            line = strip_comment(raw).strip()
            word = line.split(None, 1)[0].lower() if line else ''
            m = _IF_RE.match(line)
            if m and m.group(1).lower() == 'if':
                conds.append(m.group(2))
            elif m and conds:
                conds[-1] = m.group(2)
            elif word == 'else' and conds:
                conds[-1] = ''
            elif word == 'endif' and conds:
                conds.pop()
            for a, b in GIVE_RE.findall(line):
                for c in conds:
                    for qa, qb, _, n in _JOURNAL_IS.findall(c):
                        out.add((pick(qa, qb).lower(), int(n), pick(a, b).lower()))
    return out


def link_given(world, quests):
    """A stage nothing follows in the data, where a script then hands you an item a later step of the same quest
    wants (given_at): that step comes next. The Citadels' false Sunder (20) is followed by the real Sunder (15),
    which the ash statue in Vemynal, Hall of Torque gives; until 0.7.9 the journal showed nothing there, and with
    "last entry means done" it called the quest finished, 20 being its highest entry."""
    for qid, n, item in sorted(given_at(world)):
        q = quests.get(qid)
        st = q and q['stages'].get(n)
        if not st or st.get('next') or st.get('finished') or st.get('end'):
            continue
        wants = [m for m, other in sorted(q['stages'].items()) if m != n and any(
            r.get('type') in ('DIS', 'IX', 'ITEM') and (r.get('variable') or '').lower() == item
            for blk in other['requirements'] for r in blk)]
        if wants:
            st['then'] = wants[:1]  # (not 'next': the journal takes no next stage below the one the quest is at)


def skip_unwritten(world, quests):
    """A stage nothing writes, with nothing known to lead to it, isn't the next stage: what follows it is. Riratah's
    Trade Requests (Arvesa - An Armiger's Tale) has an entry at 6 that no answer or script writes, and the stage
    after 5 was taken to be 6, so the journal had no step until the lists were in (0.7.10). Whole quests no one can
    be in (cut ones) are left as they are: nothing points into them from a stage that is written."""
    written = set()
    for text in world.scripts.values():
        written.update(result_stages(text))
    for d in world.dials.values():
        for i in d['infos'].values():
            written.update(result_stages(i.get('result') or ''))
    for qid, q in quests.items():
        st_all = q['stages']
        dead = {s for s, st in st_all.items() if s > 0 and not st['requirements'] and (qid, s) not in written}
        if not dead or all(s in dead for s in st_all if s > 0):
            continue

        def onward(s, seen):
            if s not in dead:
                return [s]
            if s in seen:
                return []
            seen.add(s)
            out = []
            nxt = list(st_all[s].get('next') or [])
            if st_all[s].get('nextIndex') is not None and st_all[s]['nextIndex'] not in nxt:
                nxt.insert(0, st_all[s]['nextIndex'])
            for n in nxt:
                for m in onward(n, seen):
                    if m not in out:
                        out.append(m)
            return out
        for s, st in st_all.items():
            if s in dead or not (st.get('next') or st.get('nextIndex') is not None):
                continue
            # (one with nothing written after it either stays: the journal still has nothing to say there, rather
            # than taking the next stage up, which may be another branch - What about the Thieves Guild? at 10)
            nxt = []
            for n in st.get('next') or []:
                after = [m for m in onward(n, set()) if m != s] or [n]
                for m in after:
                    if m not in nxt:
                        nxt.append(m)
            ni = st.get('nextIndex')
            if ni in dead:
                after = [m for m in onward(ni, set()) if m != s]
                ni = after[0] if after else ni
            if st.get('next') or nxt:
                st['next'] = nxt
            if ni is None:
                st.pop('nextIndex', None)
            else:
                st['nextIndex'] = ni


_IF_LINE = re.compile(r'^\s*(if|elseif)\b(.*)$', re.I)
_FLAG_CMP = re.compile(r'(?<![\w>."])"?([A-Za-z_]\w*)"?\s*(==|=)\s*(\d+)')


def flag_steps(world, quests):
    """A stage a script writes once some globals are set, each set by answers (Set X to 1 in a reply): those answers
    are its steps, each one until its global is set (a GV condition), and every one is needed ('all'). Riratah's Trade
    Requests: a script writes 10 once OR_TR1 to OR_TR4 are set, which Tytus Drateri, Balahen Drolis, Llevena Sendas
    and Vadla Guls set as they hand over their lists, and the journal had nothing to say until then (0.7.10)."""
    topic_name = {did: d['name'] for did, d in world.dials.items()}
    for qid, q in quests.items():
        for s, st in q['stages'].items():
            blocks = st['requirements']
            if not blocks or not all(all(r.get('type') in ('SCR', 'JX') for r in blk) for blk in blocks):
                continue
            sids = {r.get('script') for blk in blocks for r in blk if r.get('type') == 'SCR'}
            if len(sids) != 1:
                continue
            sid = next(iter(sids))
            text = world.scripts.get(sid) or ''
            declared = {x.lower() for x in DECL_RE.findall(text)}
            flags, conds = [], []
            for raw in text.splitlines():
                line = strip_comment(raw).strip()
                word = line.split(None, 1)[0].lower() if line else ''
                m = _IF_LINE.match(line)
                if m and m.group(1).lower() == 'if':
                    conds.append(m.group(2))
                elif m and conds:
                    conds[-1] = m.group(2)
                elif word == 'else' and conds:
                    conds[-1] = ''
                elif word == 'endif' and conds:
                    conds.pop()
                if (qid, s) in set(result_stages(line)):
                    for c in conds:
                        for g, _, v in _FLAG_CMP.findall(c):
                            if (g.lower(), int(v)) not in flags:
                                flags.append((g.lower(), int(v)))
            # (a global's own starting value isn't something set: Book Club writes 35 when the meeting is missed,
            # its state still 0)
            if not flags or any(g in declared or g in ENGINE_GLOBALS or v == 0 for g, v in flags):
                continue
            new, ok = [], True
            for g, v in flags:
                setter = re.compile(r'\bset\s+' + re.escape(g) + r'\s+to\s+' + str(v) + r'\b', re.I)
                if any(setter.search(t) for t in world.scripts.values()):
                    ok = False  # (a script sets it too: not only the answers)
                    break
                who = []
                for did, d in world.dials.items():
                    if d.get('type') == 4:
                        continue
                    for i in d['infos'].values():
                        if setter.search(i.get('result') or '') and i.get('actor') and (did, i['actor']) not in who:
                            who.append((did, i['actor']))
                if not who:
                    ok = False
                    break
                jx = [dict(r) for blk in blocks[:1] for r in blk if r.get('type') == 'JX']
                for did, actor in who:
                    topic = '#dia: ' + topic_name[did]
                    new.append([{'type': 'DIA', 'operator': 48, 'variable': topic},
                                {'type': 'ACT', 'operator': 48, 'variable': topic, 'object': actor},
                                {'type': 'GV', 'operator': 49, 'variable': g, 'value': float(v)}] + jx)
            if ok and new:
                st['requirements'] = new
                if len(flags) > 1:
                    st['all'] = True


START_RE = re.compile(r'\bstartscript\s*,?\s*' + ID, re.I)


def _script_only(st):
    return bool(st['requirements']) and all(
        any(r.get('type') == 'SCR' for r in blk) for blk in st['requirements'])


def started_scripts(world, quests):
    """An answer that writes a stage and starts a script, which goes on to write a later stage of the same quest
    only it writes: that stage comes next. Vedam Dren's "Let's begin" writes the Grand Council's 15 and starts
    OR_Ves_GCChecker, which writes 20 once the Houses have settled; nothing linked 15 to 20, so the only step the
    journal had there was 50, asking Galdal Omayn to begin the assault - The Bitter End's step, giving up the
    Council (0.7.11). The nearest such stage, below the answer's own (then) only when none is above it."""
    for d in world.dials.values():
        if d['type'] == 4:
            continue
        for i in d['infos'].values():
            res = i.get('result') or ''
            if 'startscript' not in res.lower():
                continue
            mine = sorted(set(result_stages(res)))
            for m in START_RE.finditer(res):
                sid = pick(m.group(1), m.group(2)).lower()
                text = world.scripts.get(sid)
                if not text:
                    continue
                later = set(result_stages(text))
                for qid, s in mine:
                    q = quests.get(qid)
                    st = q and q['stages'].get(s)
                    if not st or st.get('finished') or st.get('end'):
                        continue
                    # (every way into it this script: not one another script also writes, with steps of its own -
                    # Felsen Sethandus's escape, 60, which his own script writes too)
                    ts = sorted(t for qq, t in later if qq == qid and t != s and t in q['stages']
                                and _script_only(q['stages'][t]) and all(
                                    any(r.get('type') == 'SCR' and r.get('script') == sid for r in blk)
                                    for blk in q['stages'][t]['requirements']))
                    up = [t for t in ts if t > s]
                    if up:
                        t = up[0]
                        nxt = list(st.get('next') or [])
                        if t not in nxt and st.get('nextIndex') != t:
                            st['next'] = sorted(nxt + [t])
                            ni = st.get('nextIndex')
                            if ni is not None and (q['stages'].get(ni) or {}).get('finished'):
                                st['nextIndex'] = t  # (not an ending to head for: the Council's 50, given up on)
                    elif ts and not st.get('next') and st.get('nextIndex') is None:
                        st.setdefault('then', [ts[-1]])


_CMP_LINE = re.compile(r'(?<![\w>."])"?([A-Za-z_]\w*)"?\s*(==|>=|>|=)\s*(\d+)')
_CMP_OP = {'==': 48, '=': 48, '>=': 51, '>': 50}
_NOT_YET = {48: 49, 51: 52, 50: 53}  # (the condition on the step: until it holds)


def _journal_lines(text):
    """(quest, stage, the conditions of the ifs it is inside) for each Journal line of a script."""
    out, conds = [], []
    for raw in text.splitlines():
        line = strip_comment(raw).strip()
        word = line.split(None, 1)[0].lower() if line else ''
        m = _IF_LINE.match(line)
        if m and m.group(1).lower() == 'if':
            conds.append(m.group(2))
        elif m and conds:
            conds[-1] = m.group(2)
        elif word == 'else' and conds:
            conds[-1] = ''
        elif word == 'endif' and conds:
            conds.pop()
        for qid, n in result_stages(line):
            out.append((qid, n, list(conds)))
    return out


def settled_steps(world, quests):
    """A stage a script writes once it has written each of some other quests (its own variables keeping count): the
    steps are those quests', every one needed (all), each until its quest has an entry. The Grand Council's 20 is
    written once OR_Ves_GCChecker has had each Great House pledge (its quest at 10) or withdraw (5); a House pledges
    once two of its demands are granted, the answers to "present their demands" that add to OR_RedSup, OR_HlaSup and
    OR_TelSup (0.7.11). The steps come from the answers that add to or set what the script waits on for the
    quest's highest entry; failing those, from that entry's own ways."""
    topic_name = {did: d['name'] for did, d in world.dials.items()}
    for qid, q in quests.items():
        for s, st in q['stages'].items():
            blocks = st['requirements']
            if not blocks or not all(all(r.get('type') in ('SCR', 'JX') for r in blk) for blk in blocks):
                continue
            sids = {r.get('script') for blk in blocks for r in blk if r.get('type') == 'SCR'}
            if len(sids) != 1:
                continue
            text = world.scripts.get(next(iter(sids))) or ''
            declared = {x.lower() for x in DECL_RE.findall(text)}
            lines = _journal_lines(text)
            mine = [c for qq, n, c in lines if qq == qid and n == s]
            if not mine or any(g.lower() not in declared for c in mine[0] for g, _, _ in _CMP_LINE.findall(c)):
                continue
            others = {}
            for qq, n, c in lines:
                if qq != qid and qq in quests:
                    others.setdefault(qq, []).append((n, c))
            if not others or not mine[0]:
                continue
            new = []
            for oq, found in sorted(others.items()):
                low = min(n for n, _ in found)
                top = max(n for n, _ in found)
                until = {'type': 'JX', 'operator': 52, 'value': float(low), 'variable': oq, 'object': 'player'}
                got = []
                for n, conds in found:
                    if n != top:
                        continue
                    for c in conds:
                        for g, op, v in _CMP_LINE.findall(c):
                            g = g.lower()
                            if g in declared or g in ENGINE_GLOBALS:
                                continue
                            v = int(v)
                            if op in ('==', '='):
                                setter = re.compile(r'\bset\s+' + re.escape(g) + r'\s+to\s+' + str(v) + r'\b', re.I)
                            else:
                                setter = re.compile(r'\bset\s+' + re.escape(g) + r'\s+to\s*\(?\s*' + re.escape(g)
                                                    + r'\s*\+\s*1\b', re.I)
                            for did, d in world.dials.items():
                                if d.get('type') == 4:
                                    continue
                                for i in d['infos'].values():
                                    if not setter.search(i.get('result') or '') or not i.get('actor'):
                                        continue
                                    topic = '#dia: ' + topic_name[did]
                                    blk = [{'type': 'DIA', 'operator': 48, 'variable': topic},
                                           {'type': 'ACT', 'operator': 48, 'variable': topic, 'object': i['actor']},
                                           {'type': 'GV', 'operator': _NOT_YET[_CMP_OP[op]], 'variable': g,
                                            'value': float(v)}, dict(until)]
                                    if blk not in got:
                                        got.append(blk)
                if not got:
                    for blk in quests[oq]['stages'].get(top, {}).get('requirements') or []:
                        if not any(r.get('type') == 'SCR' for r in blk):
                            got.append([dict(r) for r in blk] + [dict(until)])
                if not got:
                    new = []
                    break
                new.extend(got)
            if new:
                st['requirements'] = new
                if len(others) > 1:
                    st['all'] = True


def build(world):
    quests = {}
    for did, d in world.dials.items():
        if d['type'] != 4:
            continue
        stages = {}
        name = None
        for info in d['infos'].values():
            idx = info.get('index')
            if idx is None:
                continue
            st = stages.setdefault(idx, {'requirements': []})
            if info.get('text'):
                st['_text'] = info['text']  # (for _said_alike; not written out)
            if info.get('finished'):
                st['finished'] = True
            if info.get('named') and info.get('text'):
                name = info['text']
        if stages:
            q = {'stages': stages}
            if name:
                q['name'] = name
            quests[did] = q

    # Stages a script or a reply sets without a journal entry (SetJournalIndex, or Journal to an index that has no
    # entry, which OpenMW sets just the same: Death and Taxes' "Journal DAT_CE_arrows 31"): a quest's own step that leaves no
    # entry but that the next one waits on (Yakety Yak's 21: Hanarai's reply wants it, and only the dock worker's
    # script sets it). Kept, with what sets them, only where a reply or script then wants exactly that stage.
    silent = set()
    for text in [i.get('result') or '' for d in world.dials.values() if d['type'] != 4 for i in d['infos'].values()] \
            + list(world.scripts.values()):
        for m in JOURNAL_RE.finditer(text):  # (Journal to an index with no entry sets it all the same, in OpenMW)
            qid, idx = pick(m.group(1), m.group(2)).lower(), int(m.group(3))
            q = quests.get(qid)
            if q and idx > 0 and idx not in q['stages']:
                q['stages'][idx] = {'requirements': [], 'silent': True}
                silent.add((qid, idx))

    def add_source(quest, stage, reqs):
        q = quests.get(quest)
        if not q:
            return
        st = q['stages'].get(stage)
        if st is None:
            return
        if len(st['requirements']) < 12:
            st['requirements'].append(reqs)

    # scripts, with the objects they're on
    owners = {}
    for oid, o in world.objects.items():
        if o['script']:
            owners.setdefault(o['script'], []).append(oid)
    setters = variable_setters(world, owners)
    COUNTERS.clear()
    COUNTERS.update(find_counters(world, owners))

    # the variables a conversation sets ("set questStatus to 2" as an answer is given)
    talk_set = {m.group(1).lower() for d in world.dials.values() for info in d['infos'].values()
                for m in TALK_SET_RE.finditer(info.get('result') or '')}

    blocked = _said_already(world)
    tallies = find_tallies(world)

    # dialogue
    for did, d in world.dials.items():
        if d['type'] == 4:
            continue
        for info in d['infos'].values():
            if not info.get('result'):
                continue
            note_given(quests, info['result'])
            once = world._asked_once.get(info.get('id'))
            for quest, stage in result_stages(info['result']):
                reqs = []
                if once and once[0] != quest:
                    reqs.append({'type': 'JX', 'operator': 52, 'value': float(once[1]), 'variable': once[0],
                                 'object': 'player'})
                for r in info_requirements(world, d, info):
                    if r['type'] == 'VAR':
                        cnt = not r.get('owner') and counter_requirement(r['variable'], r['operator'], r['value'])
                        if cnt:
                            reqs.append(cnt)
                        else:
                            done = resolve_variable(world, owners, setters, r, info.get('actor'))
                            if done:
                                reqs.extend(done)
                            elif not r.get('owner'):
                                # a global no one object's script sets: the journal reads it as it is (from 0.6.1;
                                # Rise of House Telvanni's RoHT_PCKilledDukeDren, before which Velanda Omani's
                                # answer for Duke Dren's killer isn't the way on)
                                reqs.append({'type': 'TALLY' if r['variable'] in tallies else 'GV',
                                             'operator': r['operator'], 'value': r['value'],
                                             'variable': r['variable']})
                            elif (r['variable'] not in talk_set and r['variable'] not in setters
                                  and not _compare(0.0, r['operator'], r['value'])):
                                # the speaker's own variable, set only by scripts in a way that can't be told
                                # (gameRatsCured, which each of Yngling Half-Troll's blighted rats adds to as it is
                                # cured): not yet true at the start, so this answer waits on it (see
                                # drop_untold_routes). One a conversation sets (Somutis Vunnis's, as each Imperial Cult
                                # errand is taken or turned down) is the conversation's own doing, and one a script sets
                                # outright may already be set (Claudine Hesault's "floating"): no wait.
                                reqs.append({'type': 'UNTOLD', 'variable': r['variable']})
                    else:
                        reqs.append(r)
                add_source(quest, stage, reqs)
    # A script on no object that only the scripts of objects start: where those are, under the conditions they start it
    # (plain Morrowind's EndGame, which writes The Citadels of the Sixth House's 20 once the Heart of Lorkhan is struck,
    # started by the detectors in Akulakhan's Chamber; nothing led there, so the step after Dagoth Ur's final questions
    # was Azura, who only appears after; 0.7.13). Not one a conversation starts: an answer is its step (started_scripts).
    by_talk = {pick(m.group(1), m.group(2)).lower() for d in world.dials.values() for i in d['infos'].values()
               for m in START_RE.finditer(i.get('result') or '')}
    started_by = {}
    for ssid, stext in world.scripts.items():
        if 'startscript' not in stext.lower():
            continue
        objs = owners.get(ssid)
        for started, sreqs, conds in script_starts(stext, objs[0] if objs else None):
            # a global the start waits on, that one object's script sets: where that is done is the place (the Heart of
            # Lorkhan, struck until HeartDestroyed; the detectors only notice you've left it)
            for c in conds:
                m = _BARE_CMP.match(c)
                if m and m.group(1).lower() in setters:
                    got = resolve_variable(world, owners, setters, {
                        'type': 'VAR', 'operator': _CMP_OP[m.group(2)], 'value': float(m.group(3)),
                        'variable': m.group(1).lower()})
                    if got:
                        sreqs = [r for r in sreqs if r['type'] != 'DIS'] + got
            started_by.setdefault(started, []).append((ssid, objs, sreqs))
    for sid, text in world.scripts.items():
        if 'journal' not in text.lower():
            continue
        note_given(quests, text)
        objs = owners.get(sid) or [None]
        starts = started_by.get(sid) or []
        written = script_sources(text, None)
        if (not owners.get(sid) and sid not in by_talk and starts and all(o for _, o, _ in starts)
                and len(written) == 1 and _journal_outright(text)
                and not any((world.objects.get(x) or {}).get('type', '').encode() in ITEM_TYPES
                            for _, o, _ in starts for x in o)):
            # (only a script that, started, writes that one stage outright, outside any if: one that goes on watching
            # for something (a timer, a death), or that writes many quests at once (a mod's skip of the main quest), is
            # as before; and only from things that stay where they are: an item's script runs wherever it is carried,
            # so being near where it was placed isn't the step (Project Cyrodiil's ring smashed for Sielle Eumand))
            for quest, stage, reqs in written:
                for ssid, sobjs, sreqs in starts[:2]:
                    near = sreqs if any(r['type'] in ('DIS', 'DX', 'IX', 'PCL', 'CNT') for r in sreqs) else \
                        sreqs + [{'type': 'DIS', 'variable': sobjs[0], 'operator': 52, 'value': 300.0}]
                    add_source(quest, stage, [{'type': 'SCR', 'operator': 48, 'variable': sid, 'script': sid}]
                               + near + reqs)
            continue
        # the people and creatures carrying the script, for a note it writes at their death ("I have slain one of the
        # war-loving Erabenimsun"): whether that death is one the quest of the same name wants, or one that spoils it
        carriers = sorted(o for o in owners.get(sid) or []
                          if (world.objects.get(o) or {}).get('type') in ('NPC_', 'CREA'))[:MAX_CARRIERS]
        for owner in objs[:2]:
            for quest, stage, reqs in script_sources(text, owner):
                if owner and not any(r['type'] in ('DIS', 'DX', 'IX', 'PCL', 'CNT') for r in reqs):
                    # something about the object itself (picking it up, reading it, being near it)
                    reqs = reqs + [{'type': 'DIS', 'variable': owner, 'operator': 52, 'value': 300.0}]
                scr = {'type': 'SCR', 'operator': 48, 'variable': sid, 'script': sid}
                if carriers:
                    scr['by'] = carriers
                reqs = [scr] + reqs
                add_source(quest, stage, reqs)

    drop_untold_routes(quests)
    drop_other_quests_deaths(quests)
    merge_escorts(quests, world)
    wanted = {(r['variable'], r['value']) for q in quests.values() for st in q['stages'].values()
              for blk in st['requirements'] for r in blk if r.get('type') == 'JX' and r.get('operator') == 48}
    for qid, idx in silent:
        st = quests[qid]['stages'].get(idx)
        if st is not None and (not st['requirements'] or (qid, float(idx)) not in wanted):
            del quests[qid]['stages'][idx]

    for qid, pairs in blocked.items():
        if qid in quests:
            quests[qid]['_blocked'] = pairs
    ACTOR_NAMES.clear()
    ACTOR_NAMES.update({oid: o['name'] for oid, o in world.objects.items() if o.get('name')})
    for qid, q in quests.items():
        needs = {}
        for st in q['stages'].values():
            for blk in st['requirements']:
                for r in blk:
                    if r.get('type') == 'TALLY':
                        n = int(r['value']) + (1 if r['operator'] == 50 else 0) if r['operator'] in (50, 51) else None
                        needs.setdefault(r['variable'], set()).add(n)
        keep = {}
        for g, ns in needs.items():
            items = tallies.get(g) or []
            # (only a count the journal can follow: at most as many needed as there are items, so each item is one
            # of them; a count added to several times along one quest isn't)
            if None in ns or len(items) < 2 or max(ns) > len(items):
                for st in q['stages'].values():
                    for blk in st['requirements']:
                        for r in blk:
                            if r.get('type') == 'TALLY' and r['variable'] == g:
                                r['type'] = 'GV'
                continue
            out = []
            for it in items:
                it = dict(it)
                if 'q' in it or 'k' not in it:
                    # the quest the item's steps come from: one of the goal's own name (Master Neloth's vote, not
                    # Morrowind Extended Cut's quest that also gives it), else the first the item needs
                    cands = [c[1] for alt in it['a'] for c in alt if c[0] == 'J' and c[2] in (50, 51)]
                    own = [c for c in cands if c in quests and quests[c].get('name') and
                           quests[c].get('name') == q.get('name')]
                    it['q'] = own[0] if own else (cands[0] if cands else None)
                    if it['q'] is None:
                        it.pop('q')
                else:
                    # (one only a death counts for: still the quest of the goal's name where you speak with them, so
                    # that quest's entries keep the goal's list - Archmagister Gothren, asked about his vote, is the
                    # latest entry of Telvanni Hortator, and the list gave way to asking him again)
                    who = it['k'].lower()
                    for oid, other in quests.items():
                        if oid != qid and other.get('name') and other.get('name') == q.get('name') and any(
                                r.get('type') == 'ACT' and (r.get('object') or '').lower() == who
                                for st in other['stages'].values() for blk in st['requirements'] for r in blk):
                            it['q'] = oid
                            break
                out.append(it)
            keep[g] = out
        if keep:
            q['tally'] = keep
    link_stages(quests)
    link_sex_siblings(quests)
    drop_harder_ways(quests)  # (after: only what is shown, not what can follow)
    mark_failures(quests)
    link_given(world, quests)
    flag_steps(world, quests)
    started_scripts(world, quests)  # (before settled_steps: which stages only a script writes)
    settled_steps(world, quests)
    skip_unwritten(world, quests)
    for q in quests.values():
        q.pop('given', None)
        q.pop('_blocked', None)
        for st in q['stages'].values():
            st.pop('_text', None)
        for st in q['stages'].values():
            for block in st['requirements']:
                for r in block:
                    r.pop('path', None)
                    r.pop('asked', None)
                    r.pop('floor', None)
                    r.pop('askedAt', None)
                    r.pop('closes', None)
    return quests


def _other_answer(a, b):
    """Are two stages the answers to one question (agreeing to go with Hlormar Wine-Sot, or turning him down): both
    reached only by answering ("Choice") the same speaker on the same topic?"""
    def ways(st):
        out = set()
        for block in st['requirements']:
            acts = [r for r in block if r.get('type') == 'ACT']
            if len(acts) != 1 or 'choice' not in acts[0]:
                return None
            out.add((acts[0]['variable'].lower(), acts[0]['object']))
        return out or None
    wa, wb = ways(a), ways(b)
    return wa is not None and wa == wb


def _answer_paths(st):
    """For a stage reached only by answering questions, each way's answers back up the conversation (see
    choice_paths); None if any way isn't one."""
    out = []
    for block in st['requirements']:
        acts = [r for r in block if r.get('type') == 'ACT']
        if len(acts) != 1 or 'choice' not in acts[0] or not acts[0].get('path'):
            return None
        out.append(acts[0]['path'])
    return out or None


def _asked_again(st, quest, stage):
    """Whether a question that leads to a stage is asked again at this stage of the quest: having told Caius Cosades
    you won't give him the package (Report to Caius Cosades 11), he asks "Are you ready to give me the package?" once
    more, so giving it is still what comes next."""
    for block in st['requirements']:
        for r in block:
            for name, op, val in (r.get('askedAt') or []) if r.get('type') == 'ACT' else []:
                if name == quest and ((op == '0' and stage == val) or (op == '3' and stage >= val)
                                      or (op == '2' and stage > val)):
                    return True
    return False


def _sibling_answers(a, b, quest=None, stage=None):
    """Are two stages reached by different answers to the same question somewhere up one conversation (Raryn Ulvel:
    "I accept your offer" or "this is my duty alone", then "Continue"), so that having taken one, the other can't
    follow? Not two steps of one conversation (Vivec's questions one after another): those share their answers. Nor
    when the question is asked again at the stage the one taken reached (quest and stage: b's)."""
    pa, pb = _answer_paths(a), _answer_paths(b)
    if not pa or not pb:
        return False
    if quest is not None and _asked_again(a, quest, stage):
        return False

    def clash(x, y):
        took = {}
        for offer, n in x:
            took.setdefault(offer, set()).add(n)
        return any(offer in took and n not in took[offer] for offer, n in y)

    return all(clash(x, y) for x in pa for y in pb)


def _members_only(a, b):
    """Is stage a reached only by answers given to a faction's members, which stage b was reached by giving the same
    answer to the same speaker, as an outsider?"""
    def answers(st, member):
        out = set()
        for blk in st['requirements']:
            acts = [r for r in blk if r.get('type') == 'ACT' and 'choice' in r]
            if len(acts) != 1:
                return None
            pf = {r['variable'] for r in blk if r.get('type') == 'PFX'}
            if member and not pf:
                return None
            out.add((acts[0]['object'], (acts[0].get('variable') or '').lower(), acts[0]['choice'],
                     frozenset(pf)))
        return out or None
    wa = answers(a, True)
    if not wa:
        return False
    wb = [blk for blk in b['requirements']]
    for obj, topic, n, pf in wa:
        if not any(any(r.get('type') == 'ACT' and r.get('object') == obj and (r.get('variable') or '').lower() == topic
                       and r.get('choice') == n for r in blk) and not any(
                r.get('type') == 'PFX' and r['variable'] in pf for r in blk) for blk in wb):
            return False
    return True


def _members_route(a, b):
    """Is stage a reached only by answers a faction's members are given, by the speaker and topic that already gave
    stage b without asking membership? Then a is the members' version of what b already is, not what follows it
    (Hlaren Ramoran names a Redoran his Hortator outright (60); having named an outsider on Athyn Sarethi's word
    (50), there's no more to ask him). Only when membership is all a asks beyond what b asked: Edwinna Elbert's
    thanks for the stolen book (mg_stealbook 100) also want the book, so that is the way on from being asked for it.
    One such answer is enough: Brara Morvayn also names a Redoran who cleared Morvayn Manor (60), but that is still
    the members' version of the vote she gave at 50."""
    def key(r):
        return (r.get('type'), r.get('object'), (r.get('variable') or '').lower(), r.get('operator'), r.get('value'),
                r.get('choice'))
    plain = [{key(r) for r in blk} for blk in b['requirements'] if not any(r.get('type') == 'PFX' for r in blk)]
    if not a['requirements'] or not plain:
        return False
    if any(len([r for r in blk if r.get('type') == 'ACT']) != 1 or not any(r.get('type') == 'PFX' for r in blk)
           for blk in a['requirements']):
        return False
    return any(any({key(r) for r in blk if r.get('type') != 'PFX'} <= p for p in plain) for blk in a['requirements'])

def _closed(st):
    """Every way to the stage is an answer that ends its question for good (see _closes_topic)."""
    return bool(st['requirements']) and all(
        any(r.get('type') == 'ACT' and r.get('closes') for r in blk) for blk in st['requirements'])


def _conversations(st):
    """The people and topics a stage is reached by speaking of."""
    return {(r.get('object'), (r.get('variable') or '').lower())
            for blk in st['requirements'] for r in blk if r.get('type') == 'ACT'}


def _record_of_events(qid, q):
    """A quest that only records things as they happen, in any order, rather than leading anywhere: every stage set
    by a script on its own object (an ash vampire's death, picking up Keening), none of them waiting on the quest's
    own progress. Patch for Purists' "The Citadels of the Sixth House" notes each Sixth House lieutenant killed; having
    killed Dagoth Araynys, "Go to Keening" isn't what comes next."""
    stages = [s for s in sorted(q['stages']) if s > 0]
    if len(stages) < 3:
        return False
    seen = set()
    for s in stages:
        blocks = q['stages'][s]['requirements']
        if not blocks:
            return False
        for block in blocks:
            if not any(r.get('type') == 'SCR' for r in block) or any(
                    r.get('type') == 'JX' and r.get('variable') == qid for r in block):
                return False
            objs = [r.get('variable') for r in block if r.get('type') in ('DIS', 'DX')]
            if not objs or objs[0] in seen:
                return False
            seen.add(objs[0])
    return True


def _death_ending(st):
    """A stage that ends the quest with someone's death, and nothing else to do."""
    return bool(st.get('finished') and st['requirements']) and all(
        any(r.get('type') == 'DX' for r in blk) and not any(
            r.get('type') in ('ACT', 'ASK', 'PCL', 'IX', 'PUT') for r in blk) for blk in st['requirements'])


def _object_ending(st):
    """A stage that ends the quest when you use something a script watches (the floating Wabbajack fragment picked
    up), with no conversation, death, item or stage of any quest to it."""
    return bool(st.get('finished') and st['requirements']) and all(
        any(r.get('type') == 'SCR' for r in blk) and not any(
            r.get('type') in ('ACT', 'ASK', 'DX', 'IX', 'PUT', 'CNT', 'JX') for r in blk) for blk in st['requirements'])


def _turning_on(stage, contacts):
    """A stage a script sets when someone the quest has you talk to dies, whenever that is (plain Morrowind's
    ynglingScript: "I have killed the Hlaalu councilor Yngling Half-Troll", from his death at any point)."""
    reqs = stage.get('requirements') or []
    return bool(reqs) and all(
        any(r.get('type') == 'SCR' for r in blk)
        and not any(r.get('type') in ('JX', 'ACT', 'ASK', 'IX', 'PUT', 'CNT', 'DIS') for r in blk)
        and any(r.get('type') == 'DX' for r in blk)
        and all(r.get('variable') in contacts for r in blk if r.get('type') == 'DX') for blk in reqs)


def _delivered_marks(quests):
    """{quest: [(operator, stage)]}: the stages of a quest that the ending of another of the same name asks for
    (Crassius Curio names you Hlaalu Hortator once each councilor's quest is at 50 or more)."""
    marks = {}
    for qid, q in quests.items():
        for st in q['stages'].values():
            if not st.get('finished'):
                continue
            for blk in st['requirements']:
                for r in blk:
                    other = quests.get(r.get('variable')) if r.get('type') == 'JX' else None
                    # (a part of the same name: the councilors' quests are all "Hlaalu Hortator")
                    if other is not None and r['variable'] != qid and r.get('operator') in (48, 51) \
                            and q.get('name') and other.get('name') == q.get('name'):
                        marks.setdefault(r['variable'], set()).add((r['operator'], r.get('value')))
    return marks


def _counter_only(stage, qid):
    """Whether every way into the stage is a script's count (kills it counts) that names no stage of this quest."""
    reqs = stage.get('requirements') or []
    return bool(reqs) and all(
        any(r.get('type') == 'CNT' for r in blk) and not any(r.get('type') in ('ACT', 'ASK') for r in blk)
        and not any(r.get('type') == 'JX' and r.get('variable') == qid for r in blk) for blk in reqs)


def _req_key(r):
    return tuple(sorted((k, json.dumps(v, sort_keys=True)) for k, v in r.items()))


# How a journal entry reads when the quest has gone wrong (mark_failures): someone angry or let down, no reward, you
# expelled or refused further work. Said with thanks or a reward, it's a mixed ending, not a failure.
FAIL_WORDS = re.compile(
    r"\b(fail\w*|upset|angr\w*|anger\w*|furious|disappoint\w*|displeas\w*|disillusion\w*|not (?:be )?(?:very |too )?"
    r"(?:pleased|happy)|(?:wasn't|was not) (?:very |too )?(?:pleased|happy)|unhappy|frustrat\w*|outraged|horrified|"
    r"regrets?|shame|expelled|no (?:more|further) (?:tasks|duties|orders|work|dealings)|refus\w+|cannot|can no longer|"
    r"can't|won't be able|will not be able|not be able|never|lost|too late|unable|unfortunately|no reward|"
    r"paid me nothing|attacked me (?:for|after)|I murdered|no longer be able|swore vengeance|mistake|wrong|blamed|denounce|grief|saddened|sad that|"
    r"should not have|shouldn't have|before (?:I|he|she) could|without hearing|in my care|died on|"
    r"allowed someone to die|will no longer (?:talk|speak|give|offer|deal|work|trust|help)|mourn)\b", re.I)
THANKS_WORDS = re.compile(r"\b(thank\w*|reward\w*|paid me|was paid|grateful|gratitude|pleased|glad|congratulat\w*|"
                          r"praised|consoled|bounty|nevertheless)\b", re.I)
NO_THANKS = re.compile(r"(no reward|not reward|without (?:a|any) reward|nothing|didn't (?:give|pay)|did not (?:give|pay)|"
                       r"refus\w+ to (?:reward|compensate|pay)|denied any gratitude|not pleased|wasn't pleased|"
                       r"was not pleased|far from pleased)", re.I)


def _death_way(blk):
    for r in blk:
        if r.get('type') == 'DX':
            op, v = r.get('operator'), float(r.get('value') or 0)
            if (op == 50 and v >= 0) or (op == 51 and v >= 1) or (op == 48 and v >= 1):
                return True
    return False


def mark_failures(quests):
    """An ending a death leads to, whose entry reads as the quest gone wrong, is a failure (failed): "Calaniel was
    deeply upset that I killed a citizen of Dagon Fel", "Hrundi was furious that Sondaale of Shimmerene died while in my
    care". Wayfarer's Journal 0.9.17 doesn't offer the killing as a step, and marks a quest that ended so as failed. Goes
    by the entry's wording (English): a death the quest wants ("thanked me for killing the traitor") isn't one, nor an
    ending with both ("displeased, but grateful")."""
    for q in quests.values():
        for st in q['stages'].values():
            text = st.get('_text') or ''
            if not st.get('finished') or not any(_death_way(blk) for blk in st['requirements']):
                continue
            if FAIL_WORDS.search(text) and not (THANKS_WORDS.search(text) and not NO_THANKS.search(text)):
                st['failed'] = True


def link_sex_siblings(quests):
    """Stages one line writes for a woman and another, alike but for the sex, writes for a man (Nileno Dorvayn's orders:
    10 for a man, 11 for a woman; Mistress Dratha's answer: 10, plead, for a man, 50, her vote, for a woman) are two ways
    to the same point, not one after the other: what leads to one leads to the other, neither follows the other, and
    what follows one follows the other too (not what only the other sex gets). Linked as a chain, a woman given Nileno's
    orders had no step on: the way to 10 is a man's."""
    def sexed(st):
        out = {}
        for blk in st.get('requirements') or []:
            sx = [r.get('value') for r in blk if r.get('type') == 'SEX']
            if sx:
                rest = frozenset(_req_key(r) for r in blk if r.get('type') not in ('SEX', 'DISP'))
                out.setdefault(rest, set()).add(float(sx[0]))
        return out

    def sex_of(st):
        # (the sex a stage is only for: every way into it for the one sex)
        found = set()
        for blk in st.get('requirements') or []:
            sx = [float(r.get('value')) for r in blk if r.get('type') == 'SEX']
            if not sx:
                return None
            found.add(sx[0])
        return found.pop() if len(found) == 1 else None

    for q in quests.values():
        stages = q['stages']
        ways = {s: sexed(st) for s, st in stages.items()}
        sexes = {s: sex_of(st) for s, st in stages.items()}
        pairs = []
        for a, wa in sorted(ways.items()):
            for b, wb in sorted(ways.items()):
                # (the same line but for the sex: one stage for each)
                if a < b and sexes[a] != sexes[b] and any(
                        k in wb and len(wa[k] | wb[k]) == 2 and wa[k] != wb[k] for k in wa):
                    pairs.append((a, b))

        def fits(s, t):
            return t > s and (sexes[s] is None or sexes[t] is None or sexes[s] == sexes[t])
        for a, b in pairs:
            sa, sb = stages[a], stages[b]
            after = (set(sa.get('next') or []) | set(sb.get('next') or [])) - {a, b}
            for s, st in stages.items():
                nxt = set(st.get('next') or [])
                if s not in (a, b) and (a in nxt or b in nxt):
                    st['next'] = sorted(nxt | {t for t in (a, b) if fits(s, t)})
            for me, s in ((sa, a), (sb, b)):
                nxt = (set(me.get('next') or []) - {a, b}) | {t for t in after if fits(s, t)}
                if nxt:
                    me['next'] = sorted(nxt)
                else:
                    me.pop('next', None)
                if me.get('nextIndex') in (a, b) or (me.get('nextIndex') is not None and not nxt):
                    if nxt:
                        me['nextIndex'] = min(nxt)
                    else:
                        me.pop('nextIndex', None)


def drop_harder_ways(quests):
    """A way to a stage that asks for everything another way to it asks for, and a death more, is left out: Pax Redoran's
    Aryon ends "Telvanni Hortator: Odirniran" once Remasa Othril is dead, and has a line for Remasa and Milyn Faram
    both dead too; listed, it read "Kill Remasa Othril and Milyn Faram", the Telvanni you were sent to help."""
    for q in quests.values():
        for st in q['stages'].values():
            blocks = st['requirements']
            if len(blocks) < 2:
                continue
            # (only where what it asks for more is someone's death: any other extra may stand for a condition the
            # data can't describe on the easier way, and leaving it out would show that way as easier than it is)
            keys = [frozenset(_req_key(r) for r in b) for b in blocks]

            def harder(i, j):
                if not keys[j] < keys[i]:
                    return False
                extra = [r for r in blocks[i] if _req_key(r) not in keys[j]]
                return all(r.get('type') == 'DX' and r.get('operator') in (50, 51) for r in extra)
            keep = [b for i, b in enumerate(blocks)
                    if not any(j != i and harder(i, j) for j in range(len(blocks)))]
            if len(keep) < len(blocks):
                blocks[:] = keep


def _met_in_passing(stage):
    """A stage that comes from being greeted by anyone of a kind (a faction, a class, a cell), with no one named: the
    Hlaalu besieging Odirniran warn you off as you arrive. It happens on the way; it isn't where to head."""
    reqs = stage.get('requirements') or []
    return bool(reqs) and all(
        any(r.get('type') == 'ASK' and str(r.get('variable', '')).lower().startswith('#dia: greeting') for r in blk)
        and not any(r.get('type') == 'ACT' or r.get('type') in ('IX', 'PUT', 'DX', 'CNT', 'PCL') for r in blk)
        for blk in reqs)


def _said_alike(a, b, qid):
    """Whether stage b is another wording of stage a's entry, set by the same conversation: Aryon's agreement to name
    you Telvanni Hortator writes one of three near-identical entries (50, and 55 and 60 that mods added), so none of
    them follows another. (Not a second try that goes better: Baladas declines (30), then agrees (50), on the same
    question; those entries read differently.)"""
    ta, tb = a.get('_text') or '', b.get('_text') or ''
    if len(ta) < 40 or len(tb) < 40 or difflib.SequenceMatcher(None, ta, tb).ratio() < 0.9:
        return False

    def ways(st):
        out = set()
        for blk in st.get('requirements') or []:
            if not any(r.get('type') == 'ACT' for r in blk) or any(
                    r.get('type') == 'JX' and r.get('variable') == qid for r in blk):
                return None
            # (not who it's said to: the same entry for a man and for a woman is still the same entry)
            out.add(frozenset(_req_key(r) for r in blk if r.get('type') not in ('DISP', 'SEX')))
        return out or None
    # (every way into b is a way into a, conditions and all: Mistress Eldale's refusal (30) and her yes (50) read
    # almost alike, but the yes waits on more)
    wa, wb = ways(a), ways(b)
    return wa is not None and wb is not None and wb <= wa


FILTERS = ('actor', 'faction', 'class', 'race', 'cell', 'pcfaction')


def _cond_key(c):
    return c['kind'], c['func'], c['op'], c['name'].lower(), float(c.get('value', 0))


def _past(a, c):
    """Whether a condition on a quest's journal is false at a and stays so as the quest goes on (Journal X < 20, at
    20): not one that's only not yet true."""
    op, v = c.get('op') or '0', float(c.get('value', 0))
    return {'0': v < a, '4': v <= a, '5': v < a}.get(op, False)


NEG = {48: 49, 49: 48, 50: 53, 51: 52, 52: 51, 53: 50}
OP_OF = {'==': 48, '=': 48, '!=': 49, '>': 50, '>=': 51, '<': 52, '<=': 53}
TALLY_COND_RE = re.compile(
    r'^\(?\s*(getjournalindex|getdeadcount)\s*,?\s*(?:"([^"]+)"|([\w\-]+))\s*(==|!=|>=|<=|>|<|=)\s*(-?\d+)\s*\)?$', re.I)


def _tally_cond(expr):
    """A condition of a vote-counting script, as the journal checks one: ['J', quest, op, value] or ['D', who, op,
    value]; None when it's something else."""
    m = TALLY_COND_RE.match(expr.strip())
    if not m:
        return None
    kind = 'J' if m.group(1).lower() == 'getjournalindex' else 'D'
    return [kind, (m.group(2) or m.group(3)).lower(), OP_OF[m.group(4)], int(m.group(5))]


def _tally_script(text, g):
    """The items a script counts into global g, if it sets g to 0 and then adds one per item, each in an if of its own
    (Tamriel Rebuilt's CountTelvanniHortator: each councilor's vote, or their death): [[alternative, ...], ...], each
    alternative a list of conditions that all hold. None when anything in it can't be read."""
    reset = re.compile(r'^set\s+' + re.escape(g) + r'\s+to\s+0(\.0*)?$', re.I)
    inc = re.compile(r'^set\s+' + re.escape(g) + r'\s+to\s+\(?\s*' + re.escape(g) + r'\s*\+\s*1\s*\)?$', re.I)
    items, stack, chain, was_reset = {}, [], -1, False
    for raw in text.splitlines():
        line = strip_comment(raw).strip()
        if not line:
            continue
        low = line.lower()
        if reset.match(line):
            was_reset = True
            continue
        head = re.match(r'^(if|elseif)\b(.*)$', low)
        if head:
            cond = _tally_cond(head.group(2))
            if cond is None:
                return None
            if head.group(1) == 'if':
                if not stack:
                    chain += 1
                stack.append({'now': [cond], 'before': []})
            else:
                if not stack:
                    return None
                top = stack[-1]
                top['before'] = top['before'] + [[c[0], c[1], NEG[c[2]], c[3]] for c in top['now']]
                top['now'] = [cond]
            continue
        if low == 'else' or low.startswith('else ') or low.startswith('else;'):
            if not stack:
                return None
            top = stack[-1]
            top['before'] = top['before'] + [[c[0], c[1], NEG[c[2]], c[3]] for c in top['now']]
            top['now'] = []
            continue
        if low.startswith('endif'):
            if not stack:
                return None
            stack.pop()
            continue
        if inc.match(line):
            if not stack:
                return None
            path = []
            for level in stack:
                path += level['before'] + level['now']
            items.setdefault(chain, []).append(path)
            continue
        if g in low:
            return None  # g changed some other way
    if not was_reset or not items:
        return None
    return [items[k] for k in sorted(items)]


def find_tallies(world):
    """Globals that count how much of a goal is done, item by item, in a way the journal can follow:
    {global: [{'q': quest, 'k': who to kill, 'a': [[condition, ...], ...]}, ...]}.
    A script that sets the global to 0 and adds one for each item (Tamriel Rebuilt's count of Telvanni votes: each
    councilor who voted for you, or is dead), or the answers that add one as they write a quest's stage (Tamriel
    Rebuilt's count of the tribes that have named you Nerevarine). Each item: the quest its steps come from, and who
    counts dead if only a death does (Archmagister Gothren never votes for you)."""
    wanted = set()
    for d in world.dials.values():
        for i in d['infos'].values():
            for c in i['conds']:
                if c['kind'] == '2':
                    wanted.add(c['name'].lower())
    inc_any = re.compile(r'set\s+(\w+)\s+to\s+\(?\s*(\w+)\s*\+\s*1', re.I)
    by_script, by_talk, talk_bad = {}, {}, set()
    for text in world.scripts.values():
        for m in inc_any.finditer(text):
            g = m.group(1).lower()
            if g == m.group(2).lower() and g in wanted:
                by_script.setdefault(g, []).append(text)
    for d in world.dials.values():
        if d['type'] == 4:
            continue
        for i in d['infos'].values():
            r = i.get('result') or ''
            for m in inc_any.finditer(r):
                g = m.group(1).lower()
                if g != m.group(2).lower() or g not in wanted:
                    continue
                ws = [(q, st) for q, st in result_stages(r) if st > 0]
                if not ws:
                    talk_bad.add(g)
                    continue
                q, st = ws[-1]
                by_talk.setdefault(g, {}).setdefault(q, set()).add(st)
    out = {}
    for g in set(by_script) | set(by_talk):
        lists = [t for t in (_tally_script(x, g) for x in dict.fromkeys(by_script.get(g, []))) if t]
        if len(lists) == 1 and g not in by_talk and len(dict.fromkeys(by_script[g])) == 1:
            items = []
            for alts in lists[0]:
                quests = [c[1] for alt in alts for c in alt if c[0] == 'J' and c[2] in (50, 51)]
                kills = {c[1] for alt in alts for c in alt if c[0] == 'D' and c[2] in (50, 51)}
                item = {'a': alts}
                if quests:
                    item['q'] = quests[-1]
                if len(kills) == 1 and not quests:
                    item['k'] = next(iter(kills))
                items.append(item)
            out[g] = items
        elif g in by_talk and g not in by_script and g not in talk_bad:
            out[g] = [{'q': q, 'a': [[['J', q, 51, st]] for st in sorted(sts)]} for q, sts in sorted(by_talk[g].items())]
    return out


def _said_already(world):
    """For each quest, the pairs (a, b) where stage b can't follow stage a: every reply that writes b has, before it in
    its topic, a line of the same speaker that says something else once the journal is at a, needing nothing b's
    reply doesn't. Bedraflod, having given 5 gold (10), only says "I gave already", never the 10 gold of 20; Aryon,
    having given his vote (50), says so, rather than any of the other wordings of the vote mods add (55, 60)."""
    setters = {}  # (quest, stage) -> [(dial, info)], or None when a script sets it too
    for d in world.dials.values():
        if d['type'] == 4:
            continue
        for info in d['infos'].values():
            for quest, stage in result_stages(info.get('result')):
                if setters.get((quest, stage), []) is not None:
                    setters.setdefault((quest, stage), []).append((d, info))
    for text in world.scripts.values():
        for m in JOURNAL_RE.finditer(text):
            setters[(pick(m.group(1), m.group(2)).lower(), int(m.group(3)))] = None

    mentions = {}  # (dial id, quest) -> the lines of the topic, in order, with a condition on the quest

    def blocks(d, info, quest, a):
        key = (id(d), quest)
        if key not in mentions:
            mentions[key] = [d['infos'][i] for i in d['order'] if i in d['infos'] and any(
                c['kind'] == '4' and c['name'].lower() == quest for c in d['infos'][i]['conds'])]
            pos = {i: n for n, i in enumerate(d['order'])}
            d.setdefault('_pos', pos)
        before = d['_pos'].get(info['id'], -1)
        for other in mentions[key]:
            if d['_pos'].get(other['id'], 1 << 30) >= before:
                break
            if other is info:
                return False
            if other.get('result') and quest in {q for q, _ in result_stages(other['result'])}:
                continue
            if any(other.get(f) is not None and other.get(f) != info.get(f) for f in FILTERS):
                continue
            if any(other.get(f, -1) not in (-1, info.get(f, -1)) for f in ('rank', 'gender', 'pcrank')):
                continue
            if d['type'] != 4 and (other.get('index') or 0) > (info.get('index') or 0):
                continue
            mine = {_cond_key(c) for c in info['conds']}
            own = False
            ok = True
            for c in other['conds']:
                if c['kind'] == '4' and c['name'].lower() == quest:
                    if not _compare(float(a), ord(c.get('op') or '0'), float(c.get('value', 0))):
                        ok = False
                        break
                    own = True
                elif _cond_key(c) not in mine:
                    ok = False
                    break
            if ok and own:
                return True
        return False

    memo = {}

    def said(d, info, quest, a, depth=0):
        key = (id(info), quest, a)
        if key not in memo:
            memo[key] = True  # (while working it out: a question that leads back to itself)
            memo[key] = _said(d, info, quest, a, depth)
        return memo[key]

    def _said(d, info, quest, a, depth):
        # whether the line can still be said with the journal at a: what it needs of the quest holds, nothing before
        # it says something else instead, and, given as an answer, a line that asks the question can be said too
        if depth and (quest, a) in set(result_stages(info.get('result'))):
            return True  # (a question asked as it writes a: the answer comes with the journal at a)
        for c in info['conds']:
            if c['kind'] == '4' and c['name'].lower() == quest and _past(a, c):
                return False
        if blocks(d, info, quest, a):
            return False
        if _choice_of(info) is None or depth > 8:
            return True
        choice_paths(d)
        askers = [d['infos'][i] for i in d['_askers'].get(info['id']) or [] if i in d['infos']]
        return not askers or any(said(d, x, quest, a, depth + 1) for x in askers)

    out = {}
    for (quest, b), lines in setters.items():
        if not lines:
            continue
        q = world.dials.get(quest)
        if q is None or q['type'] != 4:
            continue
        stages = {i.get('index') for i in q['infos'].values() if i.get('index')}
        for a in stages:
            if a and a < b and not any((quest, a) in set(result_stages(info.get('result'))) or said(d, info, quest, a)
                                       for d, info in lines):  # (the same line writing both: one after the other)
                out.setdefault(quest, set()).add((a, b))

    # Answers only given in the conversation that writes another quest's stage: the question is asked as that stage is
    # written, and can't be asked again once it has been. Tamriel Rebuilt's "Continue" after Aryon's vote (B7_AryonHort
    # 50 or 55) is the only way to his word on the mainland councilors (TR_B7_AryonHort); once he has voted he only
    # says so. {info id: (quest, stage)}: the answer needs that quest still below that stage.
    world._asked_once = {}
    for d in world.dials.values():
        if d['type'] == 4:
            continue
        for info in d['infos'].values():
            if _choice_of(info) is None or not info.get('result'):
                continue
            own = {q for q, _ in result_stages(info['result'])}
            if not own:
                continue
            choice_paths(d)
            # (back up the conversation to the questions that write another quest's stage: each way to this answer
            # must pass one)
            roots, marks, todo, seen = [], set(), [info], set()
            while todo:
                x = todo.pop()
                if id(x) in seen:
                    continue
                seen.add(id(x))
                ws = [(q, st) for q, st in result_stages(x.get('result')) if q not in own and st > 0] \
                    if x is not info else []
                askers = [d['infos'][i] for i in d['_askers'].get(x['id']) or [] if i in d['infos']]
                if ws:
                    roots.append(x)
                    marks |= set(ws)
                elif _choice_of(x) is not None and askers and len(seen) < 32:
                    todo.extend(askers)
                else:
                    roots = None
                    break
            if not roots:
                continue
            quests_marked = {q for q, _ in marks or ()}
            if len(quests_marked) != 1:
                continue
            quest = quests_marked.pop()
            low = min(st for _, st in marks)
            if not any(said(d, r, quest, st) for r in roots for q, st in marks if q == quest):
                world._asked_once[info['id']] = (quest, low)
    return out


SAID_ALIKE = True


def _cannot_follow(q, s, t, qid):
    if s > 0 and not q['stages'][s]['requirements']:
        return False  # (a stage nothing is known to write: left as it was)
    return (s, t) in q.get('_blocked', ()) or (SAID_ALIKE and _said_alike(q['stages'][s], q['stages'][t], qid))


def _named_talk(stage):
    return any(r.get('type') == 'ACT' and r.get('object') for blk in stage.get('requirements') or [] for r in blk)


def link_stages(quests):
    """The stages that can follow each stage (next) and the one to head for (nextIndex)."""
    marks = _delivered_marks(quests)
    for qid, q in quests.items():
        if _record_of_events(qid, q):
            continue
        idxs = sorted(q['stages'])
        held = set()  # stages whose way on left out an ending a script watches for (below)
        contacts = {r.get('object') for st in q['stages'].values() for blk in st['requirements'] for r in blk
                    if r.get('type') == 'ACT' and r.get('object')}
        for i, s in enumerate(idxs):
            st = q['stages'][s]
            nxt, answered, on = [], False, None
            extra = []  # answers asked at this stage, by what their questions need (see _askers_items)
            later = set()  # endings a script watches for you to use, left out once something else follows (below)
            sibling_answered = False
            stages = q['stages']
            # Done with, as far as the ending of another quest of the same name is concerned (Yngling Half-Troll's
            # vote, which Crassius Curio counts once it's at 50): killing them now isn't the step after; this part
            # waits on that ending
            delivered = s > 0 and any((op == 51 and s >= v) or (op == 48 and s == v) for op, v in marks.get(qid, ()))
            for t in idxs:
                if t <= s:
                    continue
                if delivered and _turning_on(q['stages'][t], contacts):
                    continue
                if _cannot_follow(q, s, t, qid):
                    continue  # (see _said_already, _said_alike)
                # (the stages its questions are asked at, which an answer takes from them, only say an answer can
                # follow here: what else follows is worked out as before, and these are added after)
                oks = [holds(block, qid, s) for block in stages[t]['requirements']]
                if not any(oks) and any(holds(block + [f for r in block for f in r.get('floor') or ()], qid, s)
                                        for block in stages[t]['requirements']):
                    extra.append(t)
                if s <= 0 and _counter_only(stages[t], qid) and any(
                        0 < u < t and stages[u]['requirements'] for u in idxs):
                    # a script's count partway through (Morrowind Extended Cut's "Associates of Traitors": Attelivupis
                    # and his four guards, killed at the meeting Orvas Dren sends you to) isn't how the quest begins,
                    # when stages before it are: those come first
                    continue
                if _members_only(stages[t], st):
                    # what the same answer gets a member of a faction, where this stage is what an outsider got (Hlaren
                    # Ramoran names a Redoran his Hortator outright; to an outsider he says to win Athyn Sarethi first)
                    continue
                if any(oks) and _closed(st) and _sibling_answers(stages[t], st):
                    # another answer to a question this stage's answer ended for good (Morrowind Extended Cut's
                    # Hlireni Indavel: having danced for her, threatening her is no longer on offer); answered, so a
                    # script that names no stage moves it on (Sinnammu Mirpal brought to the Inner Shrine)
                    answered = True
                    continue
                if any(oks):
                    nxt.append(t)
                # A way to end the quest that names no stage of it (Ranis Athrys taking Manwe's dues: the game tries
                # her answers in order, so the ones before it catch the other stages) can follow any stage once the
                # quest has begun; but not the other answer to the question that led here (Hlormar Wine-Sot: agreeing
                # to go with him or turning him down are two answers to the same question, so having agreed, turning
                # him down is no longer what comes next).
                elif None in oks and s > 0 and stages[t].get('finished'):
                    if _object_ending(stages[t]) and any(
                            s < u < t and not stages[u].get('finished') and stages[u]['requirements'] for u in idxs):
                        # something a script watches for you to use (Brushstrokes of Chaos's Wabbajack fragment) is
                        # where the quest's stages lead, not a way round them: it follows only once none are left
                        # (from the stage Andreas Tucca tells you where it is, not from when the Artist asks for it)
                        later.add(t)
                    if _other_answer(stages[t], st):
                        answered = True
                    else:
                        nxt.append(t)
                elif None in oks and s > 0 and _sibling_answers(stages[t], st, qid, s):
                    # the other answer to the question that led here, though it doesn't end the quest (plain
                    # Morrowind's Pemenie turned down): answered all the same, if all that follows is a death
                    sibling_answered = True
            if sibling_answered and nxt and all(_death_ending(stages[t]) for t in nxt):
                # someone to escort: all that follows is their death, of the one just answered (Pemenie, the pilgrim);
                # not someone else's (the Glenmoril witch turned down, and the ritual's werewolf dead)
                speakers = set()
                for blk in st['requirements']:
                    speakers |= set(_actors(blk))
                victims = {r['variable'] for t in nxt for blk in stages[t]['requirements'] for r in blk
                           if r.get('type') == 'DX'}
                if victims and victims <= speakers:
                    answered = True
            if answered and all(stages[t].get('finished') for t in nxt):
                # Answered, and nothing in the quest's own stages says what comes of it: a script moves it on without
                # naming a stage (Pemenie's, once you have brought her to Gnaar Mok). That is the way on.
                for t in idxs:
                    if t > s and not stages[t].get('finished') and stages[t]['requirements'] and all(
                            holds(blk, qid, s) is None and any(r.get('type') == 'SCR' for r in blk)
                            for blk in stages[t]['requirements']):
                        on = t
                        nxt = sorted(nxt + [t])
                        break
            # an ending open already at the stage before isn't one this stage leads to: Zainab Nerevarine's other
            # endings (paying Kaushad instead), open from 22 on, aren't the step after giving Falura Llervu her presents
            # (45), which is her coming to the yurt (47, a script)
            # (endings that can come at any time are left to the rule for those, further on: Brallion's Ring)
            prev = idxs[i - 1] if i > 0 and idxs[i - 1] > 0 else None
            if nxt and all(_anytime(stages[t], qid) for t in nxt):
                prev = None
            if nxt and not on and not st.get('finished') and all(stages[t].get('finished') for t in nxt) and not any(
                    any(holds(blk, qid, s) and not (prev is not None and holds(blk, qid, prev))
                        for blk in stages[t]['requirements']) for t in nxt
                    if not _death_ending(stages[t]) and not _watched_ending(stages[t], qid)):
                # Only ways to end it follow, none of them naming this stage, or only a death that can come at any
                # time from here (Pemenie killed once you've met her) (Sendus Sathis dead, the job turned down,
                # Assantus Hansar dead): the step that moves it on is one a script or a conversation takes without
                # naming a stage either (taking Sendus his food, curing Assantus). The first such stage above, if it
                # has a step of its own; not another answer in a conversation an ending already has (Tynachos told
                # of the soul or of failing to get it: the same "speak with" either way).
                endings = set()
                for t in nxt:
                    endings |= _conversations(stages[t])
                # not past an ending that isn't a death or a script's watch (Ilvaalmu set free, before she is met
                # again in Teyn)
                before = min([t for t in nxt if not _death_ending(stages[t]) and not _watched_ending(stages[t], qid)],
                             default=None)
                for t in idxs:
                    if before is not None and t > before:
                        break
                    if t > s and not stages[t].get('finished') and stages[t]['requirements'] and all(
                            holds(blk, qid, s) is None for blk in stages[t]['requirements']):
                        if _sibling_answers(stages[t], st, qid, s):
                            # another answer to the question that led here (Raryn Ulvel sent away, or taken along
                            # into Mamaea: having sent him away, he is gone, and going with him is not what's next)
                            continue
                        if stages[t]['requirements'] == st['requirements'] and not any(
                                r.get('type') in ('ACT', 'ASK') for blk in st['requirements'] for r in blk):
                            # the other outcome of the script that led here (The Bitter Cup's sets 25 or 30 by the
                            # cup); not a conversation, whose steps can look alike (The Black Dart Gang's Narisa Adus)
                            continue
                        # (an item to bring along is part of that step: LDM - Context Matters has Bacola Closcius
                        # tell you where Caius lives only while you carry his package)
                        if any(direct(blk, qid, bring=True) for blk in stages[t]['requirements']) \
                                and not (_conversations(stages[t]) & endings):
                            on = t
                            nxt = sorted(nxt + [t])
                        break
            if nxt and on is None and not st.get('finished') and all(_anytime(stages[t], qid) for t in nxt):
                # All that follows can come at any point (a kill, a script by a place: Sabotage on Tel Eurus's Mister
                # Grumbo), none of it the step the quest is waiting on. That is a conversation that names no stage
                # either (Master Draven, whom the assistant sends you up to see): the first stage above, before those,
                # with a step of its own.
                for t in idxs:
                    if s < t < min(nxt) and not stages[t].get('finished') and any(
                            holds(blk, qid, s) is not False and direct(blk, qid)
                            and any(r.get('type') == 'ACT' for r in blk) and not any(r.get('type') == 'DX' for r in blk)
                            for blk in stages[t]['requirements']):
                        on = t
                        nxt = sorted(nxt + [t])
                        break
                if on is None:
                    # Nor one with nothing else to wait on: then the conversations before them that wait only on
                    # other quests' progress, all of them (Sabotage on Tel Eurus: naming a suspect to Draven once the
                    # leads, quests of their own, point to one; the journal shows those quests' steps meanwhile)
                    waits = [t for t in idxs if s < t < min(nxt) and not stages[t].get('finished') and any(
                        holds(blk, qid, s) is None and any(r.get('type') == 'ACT' for r in blk)
                        and not any(r.get('type') == 'DX' for r in blk)
                        and any(r.get('type') == 'JX' and r.get('variable') != qid
                                and r.get('operator') in (48, 50, 51) for r in blk)
                        for blk in stages[t]['requirements'])]
                    if waits:
                        on = waits[0]
                        nxt = sorted(nxt + waits)
            if later and any(t not in later for t in nxt + extra):
                # (worked out with them, as what follows here decides the step on; then left out, when anything else
                # follows: House Hlaalu's Stronghold built (a script, 300) isn't the step after asking Dondos Driler)
                nxt = [t for t in nxt if t not in later] or sorted(extra)
                held.add(s)
            if nxt:
                st['next'] = nxt
            higher = [t for t in idxs if t > s]
            if higher and not st.get('finished'):
                if nxt:
                    first = stages[min(nxt)]
                    if on is None and s > 0 and first['requirements'] and _anytime(first, qid) and all(
                            any(r.get('type') == 'SCR' for r in blk) and not any(
                                r.get('type') in ('ACT', 'ASK') for r in blk) for blk in first['requirements']):
                        # something a script sees happen at any point (Mister Grumbo killed) isn't the step the quest
                        # waits on, when a conversation that follows names this very stage (Master Draven, to report
                        # to now)
                        on = next((t for t in nxt if any(
                            any(r.get('type') == 'JX' and r.get('variable') == qid and r.get('operator') == 48
                                and r.get('value') == s for r in blk) and any(r.get('type') == 'ACT' for r in blk)
                            for blk in stages[t]['requirements'])), None)
                    pool = nxt + extra
                    if on is None:
                        # not a greeting met on the way, when a named conversation can come next (see
                        # _met_in_passing): Milyn Faram, whom the entry says to speak with first
                        # (only someone the entry itself names: Moranie's "give it to one of the guards" is the
                        # step, not Fentus's thanks after it)
                        said = (st.get('_text') or '').lower()
                        named = [t for t in pool if not _met_in_passing(stages[t]) and any(
                            r.get('type') == 'ACT' and r.get('object')
                            and (ACTOR_NAMES.get(r['object']) or '').lower() in said
                            and len(ACTOR_NAMES.get(r['object']) or '') >= 4
                            for blk in stages[t]['requirements'] for r in blk)]
                        if named and _met_in_passing(stages[min(pool)]):
                            pool = named
                    st['nextIndex'] = on if on is not None else min(pool)
                else:
                    # Nothing says what follows: take the first stage above that can be reached straight away, not
                    # one on another route (its steps wait on another quest's progress or the alternative's items).
                    had = {i for i, g in (q.get('given') or {}).items() if g <= s}
                    higher = [t for t in higher if not _members_only(stages[t], st)] or higher
                    # not one whose every way wants this quest elsewhere than here: Korst Wind-Eye's "Bloodmoon
                    # Prophecy" sets Castle Karstaag's 20 only to those already at 20, so from 10 the way on is 30
                    # ("Castle Karstaag", once the bear hunt is done), not 20, which can't follow
                    can = [t for t in higher if not stages[t]['requirements'] or any(
                        holds(b, qid, s) is not False for b in stages[t]['requirements'])]
                    if any(_cannot_follow(q, s, t, qid) for t in higher):
                        # (nor what can't follow it: above); with only those above, this is where it ends
                        higher = [t for t in higher if not _cannot_follow(q, s, t, qid)]
                        can = [t for t in can if t in higher]
                        if not higher:
                            st['end'] = True
                            continue
                    if delivered:
                        # (nor, done with, their death: above)
                        can = [t for t in can if not _turning_on(stages[t], contacts)]
                        higher = [t for t in higher if not _turning_on(stages[t], contacts)]
                        if not higher:
                            # where this part ends (the journal would otherwise take the first stage above as the
                            # step on: his death, again)
                            st['end'] = True
                            continue
                    # the other outcome of the very step that reached this stage, when it can't be had any more
                    # (Project Cyrodiil's alms: asked for a donation, Borgush gro-Ulius either gives (1) or doesn't
                    # (2), each only while the quest hasn't begun): with nothing else that can follow, this stage is
                    # where that quest ends. (One that can still be had is tried again: Therana, distracted (30),
                    # agrees another time (50).)
                    alts = [t for t in higher if st['requirements'] and any(
                        b in st['requirements'] for b in stages[t]['requirements'])]
                    members = [t for t in can if _members_route(stages[t], st)]
                    if (alts or members) and not [t for t in can if t not in members]:
                        st['end'] = True
                        continue
                    higher = [t for t in can if t not in members] or can or higher
                    if s <= 0:
                        # (nor, from the start, a script's count partway through: see above)
                        counted = [t for t in higher if _counter_only(stages[t], qid) and any(
                            0 < u < t and stages[u]['requirements'] for u in idxs)]
                        if counted:
                            higher = [t for t in higher if t not in counted] or higher
                            # and then the first stage, when it only waits on other quests before it: that is where
                            # the quest begins (Tamriel Rebuilt's "The Maw of Oblivion", given once the quest before
                            # it is done), not a later conversation nothing gates
                            first = min(higher)
                            if all(any(r.get('type') == 'ACT' for r in blk) and any(
                                    r.get('type') == 'JX' and r.get('variable') != qid
                                    and r.get('operator') in (48, 50, 51) for r in blk)
                                    for blk in stages[first]['requirements'] or [[]]):
                                higher = [first]
                    plain = [t for t in higher
                             if any(direct(b, qid, given=had) for b in q['stages'][t]['requirements'])]
                    st['nextIndex'] = plain[0] if plain else higher[0]
                    st['next'] = [st['nextIndex']]
            if extra and not st.get('finished') and not st.get('end'):
                st['next'] = sorted(set(st.get('next') or []) | set(extra))
                if st.get('nextIndex') is None:
                    st['nextIndex'] = min(extra)
        _detours(qid, q, held)


def _detours(qid, q, held=()):
    """Steps that are a way round, not the way on: when everything that can follow a stage leads on to one stage a
    script sets, and that stage doesn't wait on any of them, it can follow straight away too. Ahemmusa Nerevarine:
    after Sinnammu Mirpal agrees to come, the talk with Hlireni Indavel ("Player of the Game") is one way to make Ald
    Daedroth safe, but taking Sinnammu to the Inner Shrine (stage 40) is what the quest waits on."""
    stages = q['stages']
    idxs = sorted(stages)
    def onward(t, seen):
        for u in stages[t].get('next') or []:
            if u not in seen:
                seen.add(u)
                onward(u, seen)
        return seen
    for s in idxs:
        st = stages[s]
        nxt = st.get('next') or []
        if s <= 0 or st.get('finished') or not nxt or any(stages[t].get('finished') for t in nxt) or s in held:
            # (nor where an ending a script watches for was left out: it still follows, later, so this isn't where
            # everything leads to one stage. House Hlaalu's Stronghold: the queen at Shurdan-Raplay isn't to be cured
            # before the egg mine's owner asks, which the script checks and these steps can't see)
            continue
        # (only several answers in conversations as the ways round: a script's steps, an escort arriving, or the one
        # conversation that moves things on, are the way on)
        if len(nxt) < 2 or not all(stages[t]['requirements'] and all(any(r.get('type') in ('ACT', 'ASK') for r in blk)
                                                      for blk in stages[t]['requirements']) for t in nxt):
            continue
        common = None
        for t in nxt:
            reach = onward(t, set())
            common = reach if common is None else common & reach
        for c in sorted(common or ()):
            if c in nxt or stages[c].get('finished'):
                continue
            blocks = stages[c]['requirements']
            if blocks and all(any(r.get('type') in ('ACT', 'ASK') for r in blk) for blk in blocks):
                continue  # another conversation on the way round (plain Morrowind's Ordinators at Ald Daedroth)
            if blocks and all(any(r.get('type') == 'SCR' for r in blk)
                              and not any(r.get('type') in ('ACT', 'ASK') for r in blk)
                              and holds(blk, qid, s) is None for blk in blocks):
                st['next'] = sorted(nxt + [c])
            break


OBJECTIVE_TYPES = ('ACT', 'DX', 'IX', 'DIS', 'PCL', 'ASK', 'PUT', 'CNT')


def _anytime(stage, quest):
    """A stage that can come at any point of the quest: none of its ways needs the quest at or past a stage."""
    return all(not any(r.get('type') == 'JX' and r.get('variable') == quest and r.get('operator') in (48, 50, 51)
                       for r in blk) for blk in stage['requirements'])


def direct(block, quest=None, bring=False, given=()):
    """A way to a stage that waits on nothing else: it has a step to take, no other quest's progress and no item
    that only an alternative route gives. Another quest not yet past a stage (Sul-Matuul's "Third trial", until Dagoth
    Ur is dead) is a guard that already holds, not progress to wait for. bring: an item to have with you counts as part
    of the step (the way on from a stage, where nothing else is offered), not as another route; given: items the quest
    has already given you (the package for Caius Cosades), which are no other route's either."""
    if not any(r.get('type') in OBJECTIVE_TYPES for r in block):
        return False
    for r in block:
        if r.get('type') == 'JX' and not (quest and r.get('variable') != quest and r.get('operator') in (52, 53)):
            return False
        if not bring and r.get('type') == 'IX' and r.get('object') == 'player' and not r.get('asked') \
                and r.get('variable') not in given and any(
                x.get('type') == 'ACT' for x in block):
            # "talk to X once you have the item": the item comes from somewhere else first
            return False
    return True


def needed_ids(world, quests):
    ids = set()
    for q in quests.values():
        for st in q['stages'].values():
            for block in st['requirements']:
                for r in block:
                    t = r.get('type')
                    if t == 'ACT' and r.get('object'):
                        ids.add(r['object'])
                    elif t in ('DX', 'IX', 'DIS') and r.get('variable'):
                        ids.add(r['variable'])
                    elif t == 'PUT':
                        ids.add(r['variable'])
                        ids.add(r['item'])
                    elif t == 'CNT':
                        ids.update(r.get('targets') or [])
    return ids


def holders_of(world, items):
    links = {}
    for holder, inv in world.inventory.items():
        for item in inv:
            if item in items:
                links.setdefault(item, []).append(holder)
    return links


# Things a script or an answer makes appear (PlaceAtPC, PlaceAtMe, PlaceItem, PlaceItemCell): where they turn up,
# for those placed nowhere. New Ilunibi's Vile Creature, which carries the Saint's soul, appears behind you when you
# pick up the Sixth House Goblet in Soul's Slumber.
SPAWN_RE = re.compile(r'(?:' + ID + r'\s*->\s*)?\b(placeatpc|placeatme|placeitemcell|placeitem)\b\s*,?\s*' + ID
                      + r'((?:\s*,?\s*(?:"[^"]*"|-?[\d\.]+))*)', re.I)
ARG_RE = re.compile(r'"([^"]*)"|(-?[\d\.]+)')


def spawns_in(text):
    """(object placed, who places it: an explicit reference or None for the script's own, place) for each Place*
    line; place is ('near', None) or ('at', cell name or None for the placer's, (x, y, z))."""
    out = []
    for raw in text.splitlines():
        line = strip_comment(raw)
        for m in SPAWN_RE.finditer(line):
            g = m.groups()
            ref = pick(g[0], g[1]).lower() or None
            verb = g[2].lower()
            oid = pick(g[3], g[4]).lower()
            args = [x for x in ARG_RE.findall(g[5] or '')]
            if not oid:
                continue
            if verb in ('placeatpc', 'placeatme'):
                out.append((oid, ref, ('near', None)))
            elif verb == 'placeitemcell' and len(args) >= 4 and args[0][0] and all(a[1] for a in args[1:4]):
                out.append((oid, None, ('at', args[0][0], tuple(float(a[1]) for a in args[1:4]))))
            elif verb == 'placeitem' and len(args) >= 3 and all(a[1] for a in args[0:3]):
                out.append((oid, ref, ('at', None, tuple(float(a[1]) for a in args[0:3]))))
    return out


def spawn_sources(world, ids):
    """id -> [(placer id, place)] for the ids in `ids`: the placer is the object whose script places it (or the
    reference the line names, or the one speaking the answer). '#' as the placer: the place is named in full."""
    found = getattr(world, 'spawns', None)
    if found is None:
        found = {}
        by_script = {}
        for oid, o in world.objects.items():
            if o.get('script'):
                by_script.setdefault(o['script'], []).append(oid)

        def note(oid, placer, place):
            if placer and placer != 'player':
                lst = found.setdefault(oid, [])
                if (placer, place) not in lst:
                    lst.append((placer, place))

        for sid, text in world.scripts.items():
            low = text.lower()
            if 'additem' in low:
                # an item a thing's own script hands you (from 0.7.8): where that thing is. With Cutting Room Floor's
                # Dagoth Unholy Trinity, Dagoth Vemyn carries a false Sunder and the ash statue of Sunder in the Hall
                # of Torque gives you the real one, which lies nowhere else.
                for raw in text.splitlines():
                    for a, b in GIVE_RE.findall(strip_comment(raw)):
                        for h in by_script.get(sid, []):
                            note(pick(a, b).lower(), h, ('given', None))
            if 'place' not in low:
                continue
            for oid, ref, place in spawns_in(text):
                if place[0] == 'at' and place[1]:
                    note(oid, '#', place)
                elif ref and ref != 'player':
                    note(oid, ref, place)
                else:
                    for h in by_script.get(sid, []):
                        note(oid, h, place)
        for d in world.dials.values():
            for info in d['infos'].values():
                res = info.get('result')
                if not res or 'place' not in res.lower():
                    continue
                for oid, ref, place in spawns_in(res):
                    if place[0] == 'at' and place[1]:
                        note(oid, '#', place)
                    else:
                        note(oid, ref if ref and ref != 'player' else info.get('actor'), place)
        world.spawns = found
    return {oid: found[oid] for oid in ids if oid in found}


# Someone a script or an answer moves (PositionCell, Position): where they go. Caius Cosades's orders move Mehra Milo
# from the Hall of Wisdom to a cell in the Ministry of Truth; the journal looks for her there as well.
MAX_MOVED = 64  # the places someone is moved to that are kept (one each)
MOVE_RE = re.compile(ID + r'\s*->\s*\b(positioncell|position)\b((?:\s*,?\s*(?:"[^"]*"|-?[\d\.]+))*)', re.I)


def moves_in(text):
    """(who, cell name or None for outside, (x, y, z)) for each "X->PositionCell" / "X->Position" line."""
    out = []
    for raw in text.splitlines():
        line = strip_comment(raw)
        for m in MOVE_RE.finditer(line):
            g = m.groups()
            who = pick(g[0], g[1]).lower()
            if not who or who == 'player':
                continue
            args = ARG_RE.findall(g[3] or '')
            nums = [float(a[1]) for a in args if a[1]]
            if len(nums) < 3:
                continue
            if g[2].lower() == 'positioncell':
                cells = [a[0] for a in args if a[0]]
                if not cells:
                    continue
                out.append((who, cells[0], tuple(nums[:3])))
            else:
                out.append((who, None, tuple(nums[:3])))
    return out


def move_targets(world):
    """id -> [(cell name or None, (x, y, z))]: everywhere scripts and answers move someone to."""
    found = getattr(world, 'moves', None)
    if found is None:
        found = {}

        def note(who, cell, pos):
            lst = found.setdefault(who, [])
            if (cell, pos) not in lst:
                lst.append((cell, pos))

        texts = [t for t in world.scripts.values() if 'position' in t.lower()]
        for d in world.dials.values():
            for info in d['infos'].values():
                res = info.get('result')
                if res and 'position' in res.lower():
                    texts.append(res)
        for text in texts:
            for who, cell, pos in moves_in(text):
                note(who, cell, pos)
        world.moves = found
    return found


# ---- Places only a key gets you into (from 0.6.1) ----
# An interior every way into which is a door locked at 100 with a key (the Palace of Vivec: its one door, in the High
# Fane, wants Vivec's key, which Tholer Saryoni gives at the Archcanon's meeting) can't be walked into without that
# key, so a step there isn't one you can take yet. Ways in are the doors, travel services and scripts that move you
# (PositionCell); a door a script can unlock, or whose own script unlocks it, isn't counted as locked.
KEY_LOCK = 100
UNLOCK_RE = re.compile(ID + r'\s*->\s*\bunlock\b', re.I)
PLAYER_MOVE_RE = re.compile(r'\bplayer\s*->\s*positioncell\b((?:\s*,?\s*(?:"[^"]*"|-?[\d\.]+))*)', re.I)


def player_moves(world):
    """script id (lower; for a dialogue answer, its topic and info) -> the cells (lower) it moves the player to, by
    a PositionCell to a set place (not one to wherever a variable says: a way back to where you were)."""
    out = {}
    texts = list(world.scripts.items())
    for d in world.dials.values():
        for iid, info in d['infos'].items():
            if info.get('result'):
                texts.append((('#', d['name'], iid), info['result']))
    for sid, text in texts:
        if 'positioncell' in text.lower():
            for line in text.splitlines():
                for m in PLAYER_MOVE_RE.finditer(strip_comment(line)):
                    cells = [a[0] for a in ARG_RE.findall(m.group(1) or '') if a[0]]
                    if cells:
                        out.setdefault(sid, set()).add(cells[0].lower())
    return out


def key_gates(world):
    """interior cell (lower) -> the keys (lower) that get you in, for the cells you can only get into with one."""
    texts = list(world.scripts.values())
    for d in world.dials.values():
        for info in d['infos'].values():
            if info.get('result'):
                texts.append(info['result'])
    unlocked, seeds = set(), {None}  # None: outside, all of it
    # where a script sends you: from a dialogue answer or a script of no object's, anywhere; from an object's script
    # (a door that moves you on), only from where that object is (Fate of Morrowind's door into Vivec's palace is in
    # The Beginning of the End)
    moves = player_moves(world)
    on_object = {o.get('script') for o in world.objects.values() if o.get('script')}
    by_script = {}
    for oid, obj in world.objects.items():
        if obj.get('script') in moves:
            by_script.setdefault(obj['script'], []).append(oid)
    for sid, cells in moves.items():
        if sid not in on_object:
            seeds.update(cells)
    for text in texts:
        low = text.lower()
        if 'unlock' in low:
            for line in low.splitlines():
                line = strip_comment(line)
                for m in UNLOCK_RE.finditer(line):
                    unlocked.add(pick(m.group(1), m.group(2)).lower())
    # a door whose own script unlocks it (one that opens when a lever is pulled, a quest stage reached...)
    for oid, obj in world.objects.items():
        sc = obj.get('script')
        if sc and 'unlock' in (world.scripts.get(sc) or '').lower():
            unlocked.add(oid)
    for dests in world.travel.values():
        for d in dests:
            if d.get('cell'):
                seeds.add(d['cell'].lower())
    edges = {}  # cell (None = outside) -> [(to, key or None)]
    for ref in world.refs.values():
        if ref is not None and ref[0] in world.objects:
            for to in moves.get(world.objects[ref[0]].get('script'), ()):
                edges.setdefault(ref[1].lower() if isinstance(ref[1], str) else None, []).append((to, None))
    for door in world.doors.values():
        if door is None:
            continue
        key = door.get('key')
        locked = key and door.get('lock', 0) >= KEY_LOCK and door.get('obj') not in unlocked and key not in unlocked
        edges.setdefault(door['src'], []).append((door['dest'], key if locked else None))

    def spread(starts, seen):
        stack = list(starts)
        while stack:
            c = stack.pop()
            for to, key in edges.get(c, ()):
                if key is None and to not in seen:
                    seen.add(to)
                    stack.append(to)
        return seen

    reached = spread(seeds, set(seeds))
    gates = {}
    frontier = [(c, to, key) for c in reached for to, key in edges.get(c, ()) if key and to not in reached]
    for _, to, key in frontier:
        for c in spread([to], {to}):
            if c is not None and c not in reached:
                gates.setdefault(c, set()).add(key)
    return {c: sorted(keys) for c, keys in gates.items()}


# ---- Talk checks (from 0.6.0): which conversations can move each quest on, as the game would search them ----
# The game says the first line of a topic whose conditions all hold, so a line that moves a quest on is only said
# when no line before it holds. The journal checks this with what it can see in game (quest stages, what you carry,
# who is dead, your factions and level, globals), so it doesn't send you to someone who would say something else: Hlaren
# Ramoran, once he has agreed, says "You have my vote" before his answer for Redorans can come.

TALK_OPS = {'0': lambda a, b: a == b, '1': lambda a, b: a != b, '2': lambda a, b: a > b, '3': lambda a, b: a >= b,
            '4': lambda a, b: a < b, '5': lambda a, b: a <= b}
QUIET_FUNCS = {'48', '49', '62'}  # detected, alarmed, attacked: never while you talk


def _code_lines(result):
    return '\n'.join(strip_comment(l) for l in (result or '').splitlines())


def _talk_searches(world):
    """the searches the game makes: each topic on its own, the greetings 0-9 as one, in the order it searches them"""
    out = {}
    greet = []
    for key in sorted(world.dials):
        d = world.dials[key]
        lines = [d['infos'][i] for i in d['order'] if i in d['infos']]
        if d['type'] == 0:
            out[key] = (d['name'], lines)
        elif d['type'] == 2:
            greet.extend(lines)
    out['#greeting'] = ('', greet)
    for key, (_, lines) in out.items():
        for n, info in enumerate(lines):
            code = _code_lines(info.get('result'))
            info['_t'], info['_n'] = key, n
            info['_sets'] = list(result_stages(code))
            info['_offers'] = {int(x) for m in CHOICE_LINE_RE.finditer(code) for x in CHOICE_NUM_RE.findall(m.group(1))}
            info['_choice'] = next((int(c.get('value', 0)) for c in info['conds']
                                    if c['kind'] == '1' and c['func'] == '50'), None)
    return out


def _speaker(world, actor):
    o = world.objects.get(actor) if actor else None
    if not o:
        return {'id': actor} if actor else None
    return dict(o, id=actor)


def _line_parts(world, info, sp):
    """A line said by speaker sp (None: anyone the line's filters allow): False if it can't be, else its conditions
    the journal checks in game ('J quest op value' and so on) and whether any can't be checked (unsure)."""
    unsure = False
    dyn = []
    loc = world.script_locals.get((sp or {}).get('script') or '', ())
    if sp is None:
        if info.get('actor') or info.get('race') or info.get('class') or info.get('faction') or info.get('cell'):
            unsure = True
    else:
        if info.get('actor') and info['actor'] != sp['id']:
            return False, None
        for k in ('race', 'class'):
            if info.get(k) and info[k] != sp.get(k):
                return False, None
        if info.get('faction'):
            if info['faction'] != sp.get('faction'):
                return False, None
            if info.get('rank', -1) >= 0 and sp.get('rank', 0) < info['rank']:
                return False, None
        if info.get('gender', -1) in (0, 1) and bool(info['gender']) != bool(sp.get('female')):
            return False, None
        if info.get('cell'):
            unsure = True  # where they stand: not checked
    pcf = info.get('pcfaction')
    if pcf:
        dyn.append(f'F|{pcf}')
    if info.get('pcrank', -1) >= 0:
        f = pcf or (sp or {}).get('faction')
        if f:
            dyn.append(f'R|{f}|{info["pcrank"]}')
        else:
            unsure = True
    for c in info['conds']:
        k, op, name = c['kind'], c['op'], (c.get('name') or '').lower()
        v = c.get('value', 0)
        f = TALK_OPS.get(op)
        if f is None:
            unsure = True
            continue
        num = int(v) if float(v).is_integer() else v
        if k == '4':
            dyn.append(f'J|{name}|{op}|{num}')
        elif k == '5':
            dyn.append(f'I|{name}|{op}|{num}')
        elif k == '6':
            dyn.append(f'D|{name}|{op}|{num}')
        elif k == '2':
            dyn.append(f'G|{name}|{op}|{num}')
        elif k in '789A':
            if sp is None:
                unsure = True
                continue
            have = {'7': sp['id'], '8': sp.get('faction', ''), '9': sp.get('class', ''), 'A': sp.get('race', '')}[k]
            if have == name:
                return False, None
        elif k == '3':
            if sp is None:
                unsure = True
            elif name not in loc:
                return False, None  # no such local: the line never matches
            else:
                unsure = True  # its value: not checked
        elif k == 'C':
            if sp is None:
                unsure = True
            elif name in loc:
                return False, None
        elif k == '1':
            fn = c['func']
            if fn == '50':
                continue  # an answer: the talk's structure, not a condition
            if fn in QUIET_FUNCS:
                if not f(0, v):
                    return False, None
            elif fn == '06':
                dyn.append(f'L|pc|{op}|{num}')  # your level (Tholer Saryoni sees the Incarnate only from level 20)
            elif fn == '39' and (sp or {}).get('faction'):
                dyn.append(f'X|{sp["faction"]}|{op}|{num}')
            elif fn == '46' and sp is not None:
                if sp.get('faction'):
                    dyn.append(f'S|{sp["faction"]}|{op}|{num}')
                elif not f(0, v):
                    return False, None
            else:
                unsure = True
        else:
            unsure = True
    return dyn, unsure


def talk_data(world, quest_ids):
    """{quest: {'l': lines (conditions), 'g': lines that could be said instead, in the order searched, each list for a
    topic, speaker and answer, 'n': talks (line, its list in 'g' and how many of it come before the line, the talks
    that ask the question it answers, the stages whose conversation leaves it on screen, unsure, an answer), 'r': ways
    on (talk, stage it sets, speaker or '', topic or '')}}"""
    searches = _talk_searches(world)
    offers = {}
    adv = {}
    for key, (_, lines) in searches.items():
        for info in lines:
            for c in info['_offers']:
                offers.setdefault((key, c), []).append(info)
            for q, n in info['_sets']:
                if q in quest_ids:
                    adv.setdefault(q, []).append((info, n))
    parts_cache = {}

    def related(a, b):
        """lines of one file, or of a file and one of its masters"""
        fa, fb = a.get('file'), b.get('file')
        return (fa == fb or fb in world.file_masters.get(fa, ()) or fa in world.file_masters.get(fb, ()))

    def parts(info, sp):
        key = (info['id'], info['_t'], (sp or {}).get('id'))
        r = parts_cache.get(key)
        if r is None:
            r = parts_cache[key] = _line_parts(world, info, sp)
        return r

    prefix_cache = {}

    def could_block(topic, sp, choice):
        """the lines of a topic that could be said for certain instead, for this speaker and answer: (position, line,
        conditions); a line with a global in it never is (a script may change it at any time)"""
        key = (topic, (sp or {}).get('id'), choice)
        r = prefix_cache.get(key)
        if r is None:
            r = []
            for e in searches[topic][1]:
                if e.get('actor') and (sp is None or e['actor'] != sp['id']):
                    continue
                if e['_choice'] is not None and e['_choice'] != choice:
                    continue
                dyn, unsure = parts(e, sp)
                if dyn is False or unsure or any(c.startswith('G|') for c in dyn):
                    continue
                r.append((e['_n'], e, dyn))
            prefix_cache[key] = r
        return key, r

    out = {}
    for q, ways in adv.items():
        lines, line_index, talks, talk_index = [], {}, [], {}
        groups, group_cut = {}, {}

        def line_ref(info, dyn):
            key = (info['id'], info['_t'], tuple(dyn))
            if key not in line_index:
                line_index[key] = len(lines)
                lines.append(dyn)
            return line_index[key]

        def talk(info, sp, depth=0):
            key = (info['id'], info['_t'], (sp or {}).get('id'))
            if key in talk_index:
                return talk_index[key]
            dyn, unsure = parts(info, sp)
            if dyn is False:
                talk_index[key] = None
                return None
            idx = len(talks)
            talk_index[key] = idx
            gkey, cands = could_block(info['_t'], sp, info['_choice'])
            cut = sum(1 for n, _, _ in cands if n < info['_n'])
            group_cut[gkey] = max(group_cut.get(gkey, 0), cut)
            entry = [line_ref(info, dyn), gkey, cut, [], [], 1 if unsure else 0, 0 if info['_choice'] is None else 1]
            talks.append(entry)
            c = info['_choice']
            if c is not None:
                # (the questions closest to it, when there are any: the speaker's own and its own mod's lines, else
                # the files its mod builds on, else any. An answer isn't asked by another mod's line for anyone that
                # happens to offer the same number: Arvesa's dying words after Dagoth Ur answer her own "[Continue.]",
                # not a Tel Uvirith greeting with a Choice 1 for once Irarak is dead, which made them look open before
                # Dagoth Ur was)
                asks = [p for p in offers.get((info['_t'], c), ())
                        if p is not info and not (p.get('actor') and sp is not None and p['actor'] != sp['id'])]
                for near in (lambda p: bool(p.get('actor')) or p.get('file') == info.get('file'),
                             lambda p: related(p, info)):
                    if any(near(p) for p in asks):
                        asks = [p for p in asks if near(p)]
                        break
                for p in asks:
                    for pq, pn in p['_sets']:
                        if pq == q and pn not in entry[4]:
                            entry[4].append(pn)  # the conversation that sets this stage asks the question
                    if depth < 12:  # (Chalda's Caldera Priory: six questions before her offer, at 4 cut off)
                        pi = talk(p, sp, depth + 1)
                        if pi is not None and pi != idx:
                            entry[3].append(pi)
            return idx

        routes = []
        for info, n in ways:
            sp = _speaker(world, info.get('actor'))
            t = talk(info, sp)
            if t is not None:
                routes.append([t, n, info.get('actor') or '', searches[info['_t']][0]])
        if not routes:
            continue
        glist = []
        for gkey, cut in group_cut.items():
            groups[gkey] = len(glist)
            glist.append([line_ref(e, dyn) for _, e, dyn in prefix_cache[gkey][:cut]])
        for entry in talks:
            entry[1] = groups[entry[1]]
        out[q] = {'l': lines, 'g': glist, 'n': talks, 'r': routes}
    return out


TALK_BUCKETS = 64


def journal_bucket(s):
    """the journal's bucket for an id (questdata.lua): a file of the talk data per bucket"""
    h = 0
    for b in s.encode('utf-8'):
        h = (h * 31 + b) % 65536
    return h % TALK_BUCKETS


def _lua(v):
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if isinstance(v, (int, float)):
        return repr(int(v)) if float(v).is_integer() else repr(float(v))
    if isinstance(v, str):
        out = []
        for b in v.encode('utf-8'):
            if b in (34, 92):  # " and \
                out.append('\\' + chr(b))
            elif 32 <= b < 127:
                out.append(chr(b))
            else:
                out.append('\\%03d' % b)  # (three digits: a digit after it can't run on)
        return '"' + ''.join(out) + '"'
    if isinstance(v, dict):
        return '{' + ','.join(f'{k}={_lua(x)}' if k.isidentifier() else f'[{_lua(k)}]={_lua(x)}'
                              for k, x in v.items()) + '}'
    return '{' + ','.join(_lua(x) for x in v) + '}'


def _packed(v):
    """v in the journal's packed form (packed.lua): n<number>; s<length>:<bytes> t f { key value ... }, a list's keys
    from 1. One string for each quest's talk data, unpacked in game only when that quest is looked at."""
    if isinstance(v, bool):
        return b't' if v else b'f'
    if isinstance(v, (int, float)):
        return b'n%d;' % int(v) if float(v).is_integer() else ('n%.17g;' % v).encode('ascii')
    if isinstance(v, str):
        raw = v.encode('utf-8')
        return b's%d:' % len(raw) + raw
    if isinstance(v, dict):
        return b'{' + b''.join(_packed(k) + _packed(x) for k, x in v.items()) + b'}'
    return b'{' + b''.join(_packed(i + 1) + _packed(x) for i, x in enumerate(v)) + b'}'


def _lua_bytes(raw):
    out = []
    for b in raw:
        if b in (34, 92):
            out.append('\\' + chr(b))
        elif 32 <= b < 127:
            out.append(chr(b))
        else:
            out.append('\\%03d' % b)
    return '"' + ''.join(out) + '"'


def _talk_cond(text):
    p = text.split('|')
    if p[0] == 'F':
        return [p[0], p[1]]
    if p[0] == 'R':
        return [p[0], p[1], 51, int(p[2])]
    v = float(p[3])
    return [p[0], p[1], 48 + int(p[2]), int(v) if v.is_integer() else v]


def write_talks(out_dir, talks):
    """The talk data as the journal reads it, a Lua file per bucket (wj_talks/b00.lua and on, in the output folder):
    read in game when a quest first needs it, without converting it into the save. 1-based, conditions as
    {kind, id, op, value} with the quest data's ops (48 ==, 49 ~=, 50 >, 51 >=, 52 <, 53 <=). From 0.7.5 each quest's
    data is one packed string (_packed), which Wayfarer's Journal 0.9.18 unpacks when it first looks at that quest."""
    folder = os.path.join(out_dir, 'wj_talks')
    os.makedirs(folder, exist_ok=True)
    buckets = [[] for _ in range(TALK_BUCKETS)]
    for q, d in talks.items():
        e = {
            'l': [[_talk_cond(c) for c in line] for line in d['l']],
            'g': [[i + 1 for i in g] for g in d['g']],
            'n': [{'l': t[0] + 1, 'g': t[1] + 1, 'k': t[2], 'p': [i + 1 for i in t[3]], 's': t[4],
                   **({'u': True} if t[5] else {}), **({'c': True} if t[6] else {})} for t in d['n']],
            'r': [{'n': r[0] + 1, 'to': r[1], **({'who': r[2]} if r[2] else {}), 't': r[3].lower(),
                   **({'tn': r[3]} if r[3] else {})} for r in d['r']],
        }
        # (packed into a string: as tables the talk data of the quests in view took some 50 MB of the journal's memory)
        buckets[journal_bucket(q)].append(f'[{_lua(q)}]={_lua_bytes(_packed(e))}')
    for i, entries in enumerate(buckets):
        with open(os.path.join(folder, f'b{i:02d}.lua'), 'w', encoding='ascii') as f:
            f.write('-- Wayfarer Data Builder ' + VERSION + ': talk checks for Wayfarer\'s Journal\nreturn {\n')
            f.write(',\n'.join(entries))
            f.write('\n}\n')


def write_doors(out_dir, world):
    """The doors into interiors in each outside cell, for the journal's map and compass (0.7.9), a Lua file per bucket
    of the cell's "gx,gy" (wj_doors/b00.lua and on): { ["gx,gy"] = { {x, y, z, full, name, id, from} } }. Without
    them the journal has the game read in each outside cell the map shows to find its doors: 10 to 54 ms a cell.
    A cell with no such doors isn't listed (the journal takes a bucket's missing cell as none)."""
    cells = {}
    for door in world.doors.values():
        if not door or door.get('grid') is None or not door.get('dest') or not door.get('pos'):
            continue
        full = door.get('destName') or door['dest']
        m = re.search(r',\s*(.+)$', full)
        x, y, z = door['pos']
        cells.setdefault('%d,%d' % door['grid'], []).append({
            'x': round(x, 1), 'y': round(y, 1), 'z': round(z, 1), 'full': full, 'name': m.group(1) if m else full,
            'id': full, 'from': door.get('town') or ''})
    folder = os.path.join(out_dir, 'wj_doors')
    os.makedirs(folder, exist_ok=True)
    buckets = [[] for _ in range(TALK_BUCKETS)]
    for key in sorted(cells):
        lst = sorted(cells[key], key=lambda d: (d['x'], d['y'], d['full']))
        buckets[journal_bucket(key)].append(f'[{_lua(key)}]={_lua(lst)}')
    for i, entries in enumerate(buckets):
        with open(os.path.join(folder, f'b{i:02d}.lua'), 'w', encoding='ascii') as f:
            f.write('-- Wayfarer Data Builder ' + VERSION + ': doors into interiors for Wayfarer\'s Journal\nreturn {\n')
            f.write(',\n'.join(entries))
            f.write('\n}\n')
    return sum(len(v) for v in cells.values())


_TOPIC_WORD = re.compile(r"[a-z0-9'\-]+")
_TOPIC_WORD_CASED = re.compile(r"[A-Za-z0-9'\-]+")  # the same words, in the line's own letters


def _named(cased, i, n):
    """Whether the n words from i are written as a name (Ashmelech, Baar Dau, Boots of the First Settler): the first
    and every one of over three letters capitalised. Ordinary words (one more request, still alive) aren't."""
    seq = cased[i:i + n]
    return len(seq) == n and all(w[0].isupper() or w[0].isdigit() for k, w in enumerate(seq) if k == 0 or len(w) > 3)
_ADD_TOPIC = re.compile(r'addtopic\s*,?\s*"([^"]+)"|addtopic\s*,?\s*([^\s"]+)', re.I)
_JX_OPS = {48: lambda a, b: a == b, 49: lambda a, b: a != b, 50: lambda a, b: a > b, 51: lambda a, b: a >= b,
           52: lambda a, b: a < b, 53: lambda a, b: a <= b}
_INFO_OPS = {'0': lambda a, b: a == b, '1': lambda a, b: a != b, '2': lambda a, b: a > b, '3': lambda a, b: a >= b,
             '4': lambda a, b: a < b, '5': lambda a, b: a <= b}


def unheard_topics(world, quests):
    """For each quest, the stages at which a topic one of its steps asks about can't have been heard yet.

    You can only ask about a topic you know, and you learn one when a line you're shown names it (a topic's answer,
    a greeting, a persuasion reply; never a journal entry) or AddTopic adds it. A topic counts as heard by a stage
    when one of those lines could have come by then: its conditions on the quest fit a stage up to there, it isn't
    said by someone whose greeting at that stage always moves the quest on, a quest it needs can have begun, and
    (for a topic's answer) its own topic could be heard by then too. A topic a script adds, and one that took the
    quest to a stage it has passed, count as heard. A line names a topic only when it comes from a file that has the
    topic, from one made against such a file, or names it as a name (0.6.6): plain Morrowind's Hlaren Ramoran saying
    "one more request" doesn't give you Greymarch Dawn's, its Ashmelech does give you Pax Redoran's. Unsure counts
    as heard: Andreas Tucca can't be asked about the artifact of chaos at the Harbinger's message (only the Artist
    names it), and Brevel can't be asked about the hell of a mess until his greeting at 50 says it.
    """
    topics = {d['name'].lower() for d in world.dials.values() if d.get('type') == 0 and d.get('name')}
    first = {}
    for t in topics:
        words = _TOPIC_WORD.findall(t)
        if words:
            first.setdefault(words[0], []).append((t, words))
    # each file with the files it was made against, theirs included: a line from any of them can name the topic
    kin = {}

    def kin_of(f):
        if f not in kin:
            kin[f] = {f}
            for m in world.file_masters.get(f, ()):
                kin[f] |= kin_of(m)
        return kin[f]

    teach = {}
    for d in world.dials.values():
        if d.get('type') not in (0, 2, 3) or not d.get('name'):
            continue
        dname = d['name'].lower()
        for info in d['infos'].values():
            found = set()
            text = (info.get('text') or '').replace('@', ' ').replace('#', ' ')
            words = _TOPIC_WORD.findall(text.lower())
            cased = _TOPIC_WORD_CASED.findall(text)
            if len(cased) != len(words):
                cased = []
            for i, w in enumerate(words):
                for t, seq in first.get(w, ()):
                    # A line names a topic for you when it comes from a file that has the topic, or one made against
                    # such a file (Tamriel Rebuilt naming a Tamriel Data topic), or names it as a name (plain
                    # Morrowind's Ashmelech, which Pax Redoran asks about). Elsewhere the same ordinary words are
                    # chance: Hlaren Ramoran's "I have one more request" in plain Morrowind isn't how Greymarch Dawn's
                    # Artist expects you to know her "one more request".
                    if words[i:i + len(seq)] == seq and (
                            info.get('file') is None
                            or not kin_of(info['file']).isdisjoint(world.dials[t].get('files', ()))
                            or _named(cased, i, len(seq))):
                        found.add(t)
            for m in _ADD_TOPIC.finditer(info.get('result') or ''):
                found.add((m.group(1) or m.group(2)).lower())
            for t in found:
                teach.setdefault(t, []).append((dname, d['type'], info))
    by_script = set()
    for text in world.scripts.values():
        for m in _ADD_TOPIC.finditer(text or ''):
            by_script.add((m.group(1) or m.group(2)).lower())

    def stages_of(qid):
        return sorted({0} | set(quests[qid]['stages'])) if qid in quests else [0]

    def alt_key(alt):
        return tuple(sorted(json.dumps(r, sort_keys=True) for r in alt))

    def not_begun(other, qid, s):
        # the other quest can't have begun while this one is at s: its first stage needs this one further on, or
        # comes from the same thing as a later stage of this one (picking up the Wabbajack fragment)
        if other not in quests:
            return False
        started = [i for i, st in quests[other]['stages'].items() if i > 0 and st['requirements']]
        if not started:
            return False
        later = {alt_key(a) for i, st in quests[qid]['stages'].items() if i > s for a in st['requirements'] or ()}
        for alt in quests[other]['stages'][min(started)]['requirements']:
            if alt_key(alt) in later:
                continue
            if any(r.get('type') == 'JX' and r.get('variable') == qid and r.get('operator') in (48, 50, 51)
                   and (r.get('value') or 0) > s for r in alt):
                continue
            return False
        return True

    greeted = {}

    def greeted_at(qid, s):
        # people whose greeting at s always moves the quest on: nothing else they say comes before it
        if (qid, s) not in greeted:
            who = set()
            for i, st in quests[qid]['stages'].items():
                if i <= s:
                    continue
                for alt in st['requirements'] or ():
                    if not {r.get('type') for r in alt} <= {'DIA', 'JX', 'ACT'}:
                        continue
                    dia = [r for r in alt if r.get('type') == 'DIA']
                    jx = [r for r in alt if r.get('type') == 'JX']
                    if not dia or not all((r.get('variable') or '').lower().startswith('#dia: greeting') for r in dia):
                        continue
                    if not jx or not all(r.get('variable') == qid and _JX_OPS.get(r.get('operator'), lambda a, b: True)(
                            s, r.get('value') or 0) for r in jx):
                        continue
                    who |= {r['object'].lower() for r in alt if r.get('type') == 'ACT' and r.get('object')}
            greeted[(qid, s)] = who
        return greeted[(qid, s)]

    def could_come(info, qid, s):
        journal = [c for c in info.get('conds', ()) if c['kind'] == '4']
        mine = [c for c in journal if c['name'].lower() == qid]
        if not mine and (info.get('actor') or '') in greeted_at(qid, s):
            return False
        for c in journal:
            other = c['name'].lower()
            if other != qid and c['op'] in ('0', '2', '3') and (c.get('value') or 0) > 0 and not_begun(other, qid, s):
                return False
        if not mine:
            return True
        for t in stages_of(qid):
            if t > s:
                break
            if all(_INFO_OPS.get(c['op'], lambda a, b: True)(t, c.get('value') or 0) for c in mine):
                return True
        return False

    def used_by(t, qid, s):
        key = '#dia: ' + t
        return any(0 < i <= s and any(r.get('type') == 'DIA' and (r.get('variable') or '').lower() == key
                                      for alt in st['requirements'] or () for r in alt)
                   for i, st in quests[qid]['stages'].items())

    heard = {}

    def can_hear(t, qid, s, stack=()):
        if (t, qid, s) in heard:
            return heard[(t, qid, s)]
        if t in by_script or t not in topics or used_by(t, qid, s):
            return True
        if t in stack:
            return False
        ok = any(could_come(info, qid, s) and (dtype != 0 or can_hear(dname, qid, s, stack + (t,)))
                 for dname, dtype, info in teach.get(t, ()))
        if not stack:
            heard[(t, qid, s)] = ok
        return ok

    out = {}
    for qid, q in quests.items():
        asked = set()
        for st in q['stages'].values():
            for alt in st['requirements'] or ():
                for r in alt:
                    v = (r.get('variable') or '').lower()
                    if r.get('type') == 'DIA' and v.startswith('#dia: ') and v[6:] in topics:
                        asked.add(v[6:])
        for t in sorted(asked):
            unheard = [s for s in stages_of(qid) if not can_hear(t, qid, s)]
            if unheard:
                out.setdefault(qid, {})[t] = unheard
    return out


def write_output(world, quests, out_dir, files):
    os.makedirs(out_dir, exist_ok=True)
    qout = {}
    for qid, q in quests.items():
        e = {}
        if q.get('name'):
            e['name'] = q['name']
        for idx, st in sorted(q['stages'].items()):
            s = {}
            if st['requirements']:
                s['requirements'] = st['requirements']
            if st.get('next'):
                s['next'] = st['next']
            if st.get('nextIndex') is not None:
                s['nextIndex'] = st['nextIndex']
            if st.get('finished'):
                s['finished'] = True
            if st.get('then'):
                s['then'] = st['then']  # (0.7.9: a lower stage that follows this one; see link_given)
            if st.get('all'):
                s['all'] = True  # (0.7.10: every way into it is needed, not any one; see flag_steps)
            if st.get('end'):
                s['end'] = True  # an outcome nothing follows, though the quest isn't marked finished
            if st.get('failed'):
                s['failed'] = True  # (0.7.4: the quest gone wrong; see mark_failures)
            e[str(idx)] = s
        if q.get('tally'):
            e['tally'] = q['tally']  # (Wayfarer Data Builder 0.7.2: what a counted goal is made of; see find_tallies)
        qout[qid] = e
    for qid, unheard in unheard_topics(world, quests).items():
        qout[qid]['unheard'] = unheard

    ids = needed_ids(world, quests)
    placed = {}
    for ref in world.refs.values():
        if ref is None:
            continue
        oid, cell, pos = ref
        lst = placed.setdefault(oid, [])
        if len(lst) < 8:
            p = {'pos': [round(pos[0], 2), round(pos[1], 2), round(pos[2], 2)]}
            if isinstance(cell, str):
                p['name'] = cell
            elif cell is not None:
                p['grid'] = [cell[0], cell[1]]
            lst.append(p)
    gates = key_gates(world)
    # A cell counts as only a key's way in when that key can be had: it lies somewhere, a chest or a creature has it,
    # or someone gives it to you in conversation (Tholer Saryoni gives Vivec's key at the Archcanon's meeting), so the
    # journal can send you to whoever gives it. One only someone carries is for a thief to lift (Ovis Velas's key to
    # Velas Manor), and one a script hands you is part of a puzzle there (the Old Ebonheart guild's greenhouse): the
    # door is no way to tell the steps by.
    given = set()
    for text in (info.get('result') or '' for d in world.dials.values() for info in d['infos'].values()):
        if 'additem' in text.lower():
            for line in text.splitlines():
                given.update(pick(a, b).lower() for a, b in GIVE_RE.findall(strip_comment(line)))
    all_keys = {k for keys in gates.values() for k in keys}
    key_holders = holders_of(world, all_keys)
    spawned_keys = {k for k, srcs in spawn_sources(world, all_keys).items()
                    if any(place[0] != 'given' for _, place in srcs)}  # (not one a script hands you)
    to_have = {k for k in all_keys if k in given or k in placed or k in spawned_keys
               or any(world.objects.get(h, {}).get('type') != 'NPC_' for h in key_holders.get(k, ()))}
    for lst in placed.values():
        for p in lst:
            keys = [k for k in gates.get((p.get('name') or '').lower(), ()) if k in to_have]
            if keys:
                p['keys'] = keys  # only a key gets you there (one of these)
    items = {i for i in ids if i in world.objects and world.objects[i]['type'] in
             {t.decode() for t in ITEM_TYPES}}
    links = holders_of(world, items)
    # the keys to the places the quests' people and things are in (and the chests and creatures that have their
    # things), so the journal can send you to find them: where one lies, or the chest or creature that has it; not
    # someone who carries it (that's for them to give, as Tholer Saryoni gives Vivec's key, or for a thief)
    gate_keys = set()
    for oid in ids | {h for hs in links.values() for h in hs}:
        for p in placed.get(oid, ()):
            gate_keys.update(k for k in p.get('keys', ()) if k in world.objects and k not in ids)
    ids |= gate_keys
    for k, hs in holders_of(world, gate_keys).items():
        hs = [h for h in hs if world.objects.get(h, {}).get('type') != 'NPC_']
        if hs:
            links[k] = hs
    oout = {}
    wanted = ids | {h for hs in links.values() for h in hs}
    spawned = spawn_sources(world, wanted)
    moves = move_targets(world)
    for oid in wanted:
        e = {}
        if oid in placed:
            e['positions'] = placed[oid]
            if oid in moves and world.objects.get(oid, {}).get('type') in ('NPC_', 'CREA'):
                # where a script or an answer moves them to, marked 'moved': the journal looks for them there too.
                # Every place, one each (from 0.7.7): a companion is moved to dozens (Arvesa: 42, her quarters in
                # Sehren after the cavern among the last), and the first three alone missed where she is.
                ps = list(placed[oid][:6])
                seen = set()
                for cell, pos in moves[oid]:
                    where = cell.lower() if cell else (int(pos[0] // 8192), int(pos[1] // 8192))
                    if where in seen:
                        continue
                    seen.add(where)
                    p = {'pos': [round(v, 2) for v in pos], 'moved': True}
                    if cell:
                        p['name'] = cell
                    else:
                        p['grid'] = [int(pos[0] // 8192), int(pos[1] // 8192)]
                    ps.append(p)
                    if len(seen) >= MAX_MOVED:
                        break
                e['positions'] = ps
        elif oid in spawned:
            # placed nowhere: where whatever places it is (or the place the line names)
            ps = []
            sources = spawned[oid]
            if oid in links or any(place[0] != 'given' for _, place in sources):
                # (where a script hands it over only when nothing else has it: the Museum of Artifacts' cases give
                # back what you've donated, which isn't where to look for the Boots of Blinding Speed)
                sources = [(placer, place) for placer, place in sources if place[0] != 'given']
            for placer, place in sources:
                if place[0] == 'at' and place[1]:
                    ps.append({'pos': [round(v, 2) for v in place[2]], 'name': place[1]})
                    continue
                for p in placed.get(placer, []):
                    q = dict(p)
                    if place[0] == 'at':
                        q['pos'] = [round(v, 2) for v in place[2]]
                    ps.append(q)
            if ps:
                e['positions'] = ps[:8]
        if oid in links:
            e['links'] = [[h, 1.0] for h in links[oid][:6]]
        if e:
            oout[oid] = e

    def dump(name, obj):
        with open(os.path.join(out_dir, name), 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))

    # travel services (boats, silt striders, airships, guild guides): where each one stands and where it goes, so the
    # journal can point to the way to places no door leads to
    tout = []
    for ref in world.refs.values():
        if ref is None or ref[0] not in world.travel:
            continue
        oid, cell, pos = ref
        at = {'pos': [round(pos[0]), round(pos[1]), round(pos[2])]}
        if isinstance(cell, str):
            at['name'] = cell
        to = []
        for d in world.travel[oid]:
            t = {'pos': [round(d['pos'][0]), round(d['pos'][1]), round(d['pos'][2])]}
            if d['cell']:
                t['name'] = d['cell']
            to.append(t)
        tout.append({'id': oid, 'label': world.objects.get(oid, {}).get('name', ''), 'at': at, 'to': to})

    dump('quests.yaml', qout)
    write_talks(out_dir, talk_data(world, set(qout)))
    write_doors(out_dir, world)
    dump('travel.yaml', tout)
    dump('questObjects.yaml', oout)
    dump('info.yaml', {'version': 8, 'time': int(time.time()), 'format': 'yaml', 'generator':
                       'Wayfarer Data Builder ' + VERSION, 'files': files})
    return len(qout), len(oout)


def main(argv=None):
    ap = argparse.ArgumentParser(description='Quest data for Wayfarer\'s Journal.')
    ap.add_argument('--config', help='openmw.cfg of the profile (default: the one in Documents/My Games/OpenMW)')
    here = os.path.dirname(sys.executable) if getattr(sys, 'frozen', False) else os.getcwd()
    ap.add_argument('--out', default=os.path.join(here, 'questData'),
                    help='the folder to write (default: questData next to the program)')
    ap.add_argument('--remap', action='append', default=[], help='FROM=TO: read data folders under FROM at TO')
    ap.add_argument('--encoding', help='the content files\' text encoding (default: openmw.cfg\'s encoding=, else '
                    'win1252); for example gbk for Chinese')
    ap.add_argument('--no-pause', action='store_true', help='don\'t wait for Enter at the end')
    args = ap.parse_args(argv)

    cfg = args.config or default_config()
    if not cfg or not os.path.isfile(cfg):
        log('Could not find openmw.cfg; give it with --config.')
        return 1
    remaps = [tuple(r.split('=', 1)) for r in args.remap if '=' in r]
    log(f'Wayfarer Data Builder {VERSION}')
    log(f'Profile: {cfg}')
    set_encoding(args.encoding or config_encoding(cfg) or 'win1252')
    log(f'Text encoding: {TEXT_ENCODING}')
    data_dirs, content = read_config(cfg, remaps)
    plugins = [c for c in content if c.lower().endswith(('.esm', '.esp', '.omwaddon', '.omwgame'))]
    paths = find_files(data_dirs, plugins)
    world = World()
    order, missing = [], []
    for c in plugins:
        p = paths.get(c.lower())
        if p:
            order.append((c.lower(), p))
        else:
            missing.append(c)
    if missing:
        # a folder Mod Organizer left out of openmw.cfg: look beside the data folders it did list
        parents = sorted({os.path.dirname(d.rstrip('/\\')) for d in data_dirs if d})
        siblings = []
        for par in parents:
            try:
                siblings.extend(os.path.join(par, e) for e in os.listdir(par))
            except OSError:
                pass
        extra = find_files([d for d in siblings if os.path.isdir(d)], missing)
        still = []
        for c in missing:
            p = extra.get(c.lower())
            if p:
                log(f'Found {c} outside the listed data folders: {p}')
            else:
                still.append(c)
        missing = still
        order = [(c.lower(), paths.get(c.lower()) or extra.get(c.lower())) for c in plugins
                 if paths.get(c.lower()) or extra.get(c.lower())]
    world.files = [c for c, _ in order]
    if missing:
        log(f'{len(missing)} content files not found (skipped): ' + ', '.join(missing[:10])
            + (' ...' if len(missing) > 10 else ''))
    t0 = time.time()
    masters = {}
    for i, (c, p) in enumerate(order):
        masters[c] = world.read_records(i, p)
    log(f'Read {len(order)} content files in {time.time() - t0:.0f} s: {len(world.dials)} dialogue topics, '
        f'{len(world.scripts)} scripts, {len(world.objects)} objects')
    quests = build(world)
    wanted = needed_ids(world, quests)
    items = {i for i in wanted if i in world.objects}
    for hs in holders_of(world, items).values():
        wanted.update(hs)
    wanted.update(world.travel)  # where the travel services stand
    # every key, and who carries one: a step only a key gets you to becomes finding that key (from 0.6.1)
    keys = {i for i, o in world.objects.items() if o.get('key')}
    wanted.update(keys)
    moving = set(player_moves(world))  # and the things whose scripts move you elsewhere, to know where they are
    wanted.update(i for i, o in world.objects.items() if o.get('script') in moving)
    for hs in holders_of(world, keys).values():
        wanted.update(hs)
    for placers in spawn_sources(world, set(wanted)).values():  # what makes those placed nowhere appear
        wanted.update(p for p, _ in placers if p != '#')
    t1 = time.time()
    for i, (c, p) in enumerate(order):
        world.read_cells(i, p, masters[c], wanted)
    log(f'Placed objects found in {time.time() - t1:.0f} s')
    nq, no = write_output(world, quests, args.out, world.files)
    log(f'Wrote {nq} quests and {no} objects to {os.path.abspath(args.out)}')
    return 0


if __name__ == '__main__':
    code = 1
    try:
        code = main()
    except Exception as e:  # keep the window open to show what went wrong
        import traceback
        traceback.print_exc()
    if getattr(sys, 'frozen', False) and sys.stdin and sys.stdin.isatty() and '--no-pause' not in sys.argv:
        input('Press Enter to close.')
    sys.exit(code)
