"""Provider metadata only. Does not import collectors or access authentication."""
import importlib
import json
from decimal import Decimal
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / 'provider_config.json'
DISPLAY = ROOT / 'display_config.json'


def load_registry(path=None):
    entries = json.loads(Path(path or CONFIG).read_text(encoding='utf-8'))['providers']
    for key, entry in entries.items():
        if not re.fullmatch(r'[a-z][a-z0-9_]*', key) or type(entry.get('enabled')) is not bool:
            raise ValueError('Invalid provider registration')
        for name in ('query_interval_minutes', 'cache_ttl_minutes'):
            if type(entry.get(name)) is not int or entry[name] < 1:
                raise ValueError('Invalid provider interval')
        threshold = Decimal(entry['important_change'])
        if not threshold.is_finite() or threshold < 0:
            raise ValueError('Invalid provider change threshold')
        module = entry.get('collector', '')
        if module != 'codex_app_server' and not re.fullmatch(r'collectors\.[a-z][a-z0-9_]*', module):
            raise ValueError('Collector must be a local collectors module')
    return entries


def enabled_ids(registry=None):
    return tuple(key for key, entry in (registry if registry is not None else load_registry()).items() if entry['enabled'])


def is_enabled(key):
    return load_registry().get(key, {}).get('enabled') is True


def load_display(path=None):
    sections = json.loads(Path(path or DISPLAY).read_text(encoding='utf-8'))['sections']
    registry = load_registry()
    panels = set()
    for section in sections.values():
        if section['panel'] not in {'api', 'volcengine'} or section['panel'] in panels:
            raise ValueError('Duplicate or unsupported balance panel')
        panels.add(section['panel'])
        if not section.get('rows') or len(section['rows']) > 4:
            raise ValueError('Balance sections support one to four rows')
        for row in section['rows']:
            if row.get('provider') and row['provider'] not in registry:
                raise ValueError('Unregistered display provider')
            if not 0 <= row.get('decimals', 2) <= 8 or row.get('format', 'auto') not in {'auto', 'money', 'points', 'quantity'}:
                raise ValueError('Invalid display number format')
    return sections


def displayed_ids(sections=None, registry=None):
    registry = registry if registry is not None else load_registry()
    keys = ['codex'] + [row.get('provider') for section in (sections if sections is not None else load_display()).values() for row in section['rows']]
    return tuple(dict.fromkeys(key for key in keys if key and registry.get(key, {}).get('enabled')))


def collect_registered(key, **kwargs):
    entry = load_registry()[key]
    # Explicit manual collection/login remains available for disabled legacy sources.
    if entry['collector'] == 'codex_app_server':
        raise ValueError('Use the existing Codex App Server adapter')
    if entry['data_type'] == 'account_value' and entry.get('auth_ref', '').startswith('env:'):
        kwargs['api_key_env'] = entry['auth_ref'].split(':', 1)[1]
    return importlib.import_module(entry['collector']).collect(**kwargs)
