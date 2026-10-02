#!/usr/bin/env python3
import json
import sys
import time

args = sys.argv[1:]
if len(args) != 8 or args[:2] != ['agent-registry', '--authority'] or args[3] != '--profile' or args[5] != '--db' or args[7] != 'list':
    sys.exit(12)
with open(args[6], encoding='utf-8') as stream:
    fixture = json.load(stream)
if fixture.get('mode') == 'error':
    print('SECRET STDERR', file=sys.stderr)
    sys.exit(7)
if fixture.get('mode') == 'sleep':
    time.sleep(2)
if fixture.get('mode') == 'raw':
    print(fixture['data'])
else:
    print(json.dumps(fixture['data']))
