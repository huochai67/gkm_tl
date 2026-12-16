"""Project Master description arrays onto plugin keys and translate them as a unit."""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from lib.text_utils import looks_like_japanese_source

# Fields used by the community overlay. Runtime effect IDs and gameplay values
# must not be copied into translation records.
_NODE_KEYS = (
    'produceDescriptionType', 'examDescriptionType', 'examEffectType',
    'produceCardGrowEffectType', 'produceCardCategory', 'produceCardMovePositionType',
    'produceStepType', 'produceStepBusinessType', 'targetId',
)
_TEXT = re.compile(r'[ぁ-んァ-ヺ一-鿿々]')
_SEPARATOR = '¦'


def is_description(field, nodes):
    return (field.lower().endswith('producedescriptions') and isinstance(nodes, list) and bool(nodes)
            and all(isinstance(node, dict) and isinstance(node.get('text'), str) for node in nodes))


def _identity(node, keys):
    return tuple(node.get(key) for key in keys)


def _aligned(source, translated, keys):
    """A missing blank plain-text node must not shift every subsequent plain-text match."""
    if not translated:
        return {}
    active = [i for i, s in enumerate(source) if s['text'] or s.get('targetId')]
    if len(active) == len(translated) and all(
        _identity(source[i], keys) == _identity(t, keys) for i, t in zip(active, translated)
    ):
        return dict(zip(active, translated))
    positions = defaultdict(list)
    targets = defaultdict(list)
    for i, node in enumerate(source):
        positions[_identity(node, keys)].append(i)
    for node in translated:
        targets[_identity(node, keys)].append(node)
    pairs = {}
    for key, indices in positions.items():
        matches = targets[key]
        if len(indices) > len(matches):
            indices = [i for i in indices if source[i]['text'] or source[i].get('targetId')]
        # Don't steal one of several identical-key nodes after an insertion.
        if len(indices) == len(matches):
            pairs.update(zip(indices, matches))
    return pairs


def description_keys(field, source, declared):
    prefix = field + '.'
    keys = [k[len(prefix):] for k in declared if k.startswith(prefix) and k != prefix + 'text']
    return keys or [k for k in _NODE_KEYS if any(k in node for node in source)]


def _stale_number(jp, cn):
    return jp != cn and jp.isdecimal() and cn.isdecimal()


def description_item(field, source, matches, declared):
    """Return only needed overlay patches; complete primary arrays stay trusted."""
    keys = description_keys(field, source, declared)
    layers = [(row.get(field) or [], origin) for row, origin in matches]
    if layers and layers[0][1] == 'upstream':
        primary = layers[0][0]
        # Human translations can intentionally move words between nodes or omit
        # particles. Judge a complete array as a whole, not by blank text alone.
        if len(primary) == len(source) and all(
            isinstance(t.get('text'), str) and _identity(s, keys) == _identity(t, keys)
            and not _stale_number(s['text'], t['text'])
            and not (s.get('targetId') and _TEXT.search(s['text']) and not t['text'])
            for s, t in zip(source, primary)
        ):
            jp = ''.join(s['text'] for s in source)
            cn = ''.join(t['text'] for t in primary)
            if (cn.strip() or not jp.strip()) and (cn != jp or not looks_like_japanese_source(jp)):
                return None
    aligned = [(_aligned(source, rows, keys), origin) for rows, origin in layers if rows]
    nodes, slots, texts = [], [], []
    origin = 'upstream'
    for i, raw in enumerate(source):
        jp = raw['text']
        node = {k: raw[k] for k in keys if k in raw}
        node['text'] = jp
        nodes.append(node)
        for pairs, layer in aligned:
            match = pairs.get(i)
            if not match:
                continue
            cn = match.get('text')
            if not isinstance(cn, str) or _stale_number(jp, cn) or (cn == jp and looks_like_japanese_source(jp)):
                continue
            if not cn and (raw.get('targetId') or len(source) == 1) and _TEXT.search(jp):
                continue
            node['text'] = cn
            origin = layer
            break
        else:
            if _TEXT.search(jp):
                slots.append(i)
                texts.append(jp)
    if not slots and any(_TEXT.search(s['text']) for s in source) and not any(_TEXT.search(n['text']) for n in nodes):
        slots = [i for i, s in enumerate(source) if _TEXT.search(s['text'])]
        texts = [source[i]['text'] for i in slots]
        for i in slots:
            nodes[i]['text'] = source[i]['text']
    sep = _SEPARATOR
    while any(sep in s for s in texts):
        sep += _SEPARATOR
    return {
        'field': field, 'description': nodes, 'description_keys': keys, 'slots': slots, 'separator': sep,
        'jp': sep.join(texts) if slots else ''.join(s['text'] for s in source),
        'existing_cn': '' if slots else ''.join(n['text'] for n in nodes),
        'status': 'new' if slots else 'existing', 'origin': '' if slots else origin,
    }


def description_error(item, cn):
    parts = cn.split(item['separator'])
    if len(parts) != len(item['slots']):
        return f"描述必须保留 {len(item['slots'])} 个片段，用 {item['separator']} 分隔"
    for jp, text in zip(item['jp'].split(item['separator']), parts):
        if not text.strip() and jp.strip() not in ('を', 'に', 'で', 'の', 'と', 'が', 'は', 'へ'):
            return '描述中的非助词片段不能为空'
        if re.findall(r'<[^>]+>', jp) != re.findall(r'<[^>]+>', text):
            return '描述片段的格式标签与原文不一致'
        if Counter(re.findall(r'\d+|\{\w+\}|\n', jp)) != Counter(re.findall(r'\d+|\{\w+\}|\n', text)):
            return '描述片段的数字、占位符或换行不一致'
        if looks_like_japanese_source(text):
            return '描述片段仍含日文假名'
    return None


def materialize_description(item, cn):
    if not item['slots']:
        return item['description']
    if error := description_error(item, cn):
        raise ValueError(f"{item['uid']}: {error}")
    nodes = list(item['description'])
    for i, text in zip(item['slots'], cn.split(item['separator']), strict=True):
        nodes[i] = dict(nodes[i], text=text)
    return nodes
