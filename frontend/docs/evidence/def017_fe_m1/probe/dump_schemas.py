"""Dump RuntimeCreate / ConfigTemplateCreate / ConfigVersionCreate schemas from contract."""
import json

spec = json.load(open('/opt/data/projects/flash-agent/docs/contracts/openapi.json'))
schemas = spec['components']['schemas']
for name in ['RuntimeCreate', 'ConfigTemplateCreate', 'ConfigVersionCreate', 'ConfigBody']:
    s = schemas.get(name)
    if s:
        print(name, 'required=', s.get('required'))
        print('  props=', list(s.get('properties', {}).keys()))
    else:
        print(name, 'NOT FOUND')
