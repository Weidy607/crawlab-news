"""Build Crawlab 0.6.2 with the pinned file-scanner descriptor fix."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

SOURCE = Path(__file__).resolve().parent
ROOT = SOURCE.parents[1]
OUT = ROOT / 'output/crawlab-fd-fix-20261209'
STAGE = OUT / 'build'
VERSION = 'v0.6.0-beta.20211101.1936.0.20220912021203-dfee5f74dd69'
OUT.mkdir(parents=True, exist_ok=True)
STAGE.mkdir(exist_ok=True)
env = dict(os.environ, GOOS='linux', GOARCH='amd64', CGO_ENABLED='0', GOTOOLCHAIN='local')

def go(*args, capture=False):
    return subprocess.run(['go', *args], cwd=STAGE, env=env, check=True,
                          text=True, stdout=subprocess.PIPE if capture else None).stdout

for name in ('main.go', 'go.mod', 'go.sum'):
    shutil.copy2(SOURCE / name, STAGE / name)
shutil.copytree(SOURCE / 'fdregression', STAGE / 'fdregression', dirs_exist_ok=True)
info = json.loads(go('mod', 'download', '-json', 'github.com/crawlab-team/goseaweedfs@'+VERSION, capture=True))
module = STAGE / 'goseaweedfs'
shutil.copytree(info['Dir'], module, dirs_exist_ok=True)
for path in module.rglob('*'):
    if path.is_file(): path.chmod(0o644)
go('mod', 'edit', '-replace=github.com/crawlab-team/goseaweedfs=./goseaweedfs')
go('mod', 'download')
go('test', '-mod=readonly', '-p', '2', '-c', '-o', str(OUT/'baseline-fd.test'), './fdregression')
target = module / 'utils.go'
before = target.read_text(encoding='utf-8')
old = '\t\t\tf, err := os.Open(path)\n\t\t\tif err != nil {\n\t\t\t\treturn err\n\t\t\t}\n'
assert before.count(old) == 1 and before.count('Name: f.Name(),') == 1, 'unexpected upstream source'
after = before.replace(old, '\t\t\tname := path\n').replace('Name: f.Name(),', 'Name: name,')
target.write_text(after, encoding='utf-8', newline='\n')
go('test', '-mod=readonly', '-p', '2', '-c', '-o', str(OUT/'fixed-fd.test'), './fdregression')
go('build', '-mod=readonly', '-p', '2', '-trimpath', '-ldflags=-s -w', '-o', str(OUT/'crawlab-server'), '.')
artifacts = {name: hashlib.sha256((OUT/name).read_bytes()).hexdigest() for name in ('baseline-fd.test','fixed-fd.test','crawlab-server')}
(OUT/'build-manifest.json').write_text(json.dumps({'core':'v0.6.2','goseaweedfs':VERSION,'artifacts':artifacts,'fix':'Remove unnecessary os.Open from ListFilesRecursive; preserve Name/Path/Md5 metadata'},indent=2),encoding='utf-8')
print(json.dumps(artifacts), flush=True)
