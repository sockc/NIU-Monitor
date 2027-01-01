import io
import os
import pathlib
import shutil
import subprocess
import tarfile
import tempfile
import unittest

BASE='6b16a207c0c8184376dce368b51340646a79c5b0'
CANDIDATE='a'*40
SCRIPT=pathlib.Path(__file__).resolve().parents[1]/'scripts/upgrade-motodash-rc7.4.sh'

# Isolated mock entrypoint test. No actual Docker, Git network, NIU or VPS.
GIT=r'''#!/usr/bin/env bash
echo "git $*" >> "$FAKE_LOG"
case "$*" in
"rev-parse --show-toplevel") echo "$FAKE_ROOT";;
"rev-parse HEAD") cat "$FAKE_HEAD";;
"rev-parse FETCH_HEAD") echo "$FAKE_CANDIDATE";;
"diff --quiet"|"diff --cached --quiet"|"fetch origin refs/heads/verify/motodash-rc7.4-control-bridge"|"merge-base --is-ancestor "*) :;;
"archive $FAKE_CANDIDATE") cat "$FAKE_ARCHIVE";;
"switch --detach "*) printf '%s\n' "$3" > "$FAKE_HEAD";;
"cat-file -t "*) echo commit;;
*) echo "unknown Git command" >&2;exit 9;;
esac
'''
DOCKER=r'''#!/usr/bin/env bash
echo "docker $* refresh=$NIU_AUTO_REFRESH" >> "$FAKE_LOG"
case "$1" in
compose)
  if [[ "$*" == *"ps -a -q niu" ]];then printf '%064d\n' 0
  elif [[ "$*" == *"build niu" && "$*" != *"--no-build"* && "$FAKE_BUILD_FAIL" == 1 ]];then exit 8
  elif [[ "$*" == *"up -d --no-build"* ]];then echo true > "$FAKE_STATE"
  else :;fi;;
stop)
  if [[ "$FAKE_STOP_FAIL" == 1 ]];then exit 124;fi
  if [[ "$FAKE_STILL_RUNNING" != 1 ]];then echo false > "$FAKE_STATE";fi;;
inspect)
  case "$*" in
  *Config.Labels*com.docker.compose.project.config_files*) printf '%s/compose.yaml,%s/compose.dash-read.yaml%s\n' "$FAKE_ROOT" "$FAKE_ROOT" "$FAKE_EXTRA";;
  *Config.Labels*com.docker.compose.project*) echo niu-monitor;;
  *Config.User*) printf '%s:%s\n' "$(id -u)" "$(id -g)";;
  *Config.Env*) echo NIU_AUTO_REFRESH=0; [[ "$FAKE_CONTROL" == 1 ]] && echo NIU_DASH_CONTROL=1; :;;
  *State.Running*) cat "$FAKE_STATE";;
  *Config.Image*) echo niu-monitor-niu;;
  *Image*) printf 'sha256:%064d\n' 1;;
  *) echo "unknown inspect" >&2;exit 9;;
  esac;;
image) :;;
*) exit 9;;
esac
'''
PYTHON=r'''#!/usr/bin/env bash
echo "python mock $*" >> "$FAKE_LOG"
if [[ "$1" == "-" ]];then cat >/dev/null; echo "mock 401";fi
exit 0
'''

@unittest.skipIf(os.getuid()==0,'upgrade requires the original non-root service user')
class Rc74UpgradeScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();base=pathlib.Path(self.tmp.name)
        self.root=base/'checkout';self.root.mkdir()
        for d in ('config','data','backups'):(self.root/d).mkdir(mode=0o700)
        (self.root/'config/config.json').write_text('synthetic-config')
        (self.root/'data/niu.db').write_text('synthetic-db')
        (self.root/'data/auth-cache.json').write_text('synthetic-auth')
        (self.root/'.env').write_text('NIU_AUTO_REFRESH=0\n')
        self.head=base/'head';self.head.write_text(BASE+'\n')
        self.state=base/'state';self.state.write_text('true\n')
        self.log=base/'calls';self.log.touch()
        self.archive=base/'source.tar'
        with tarfile.open(self.archive,'w') as tar:
            tar.add(SCRIPT,arcname='scripts/upgrade-motodash-rc7.4.sh')
        binaries=base/'bin';binaries.mkdir()
        for name,source in [('git',GIT),('docker',DOCKER),('python3',PYTHON)]:
            p=binaries/name;p.write_text(source);p.chmod(0o755)
        self.env={**os.environ,'PATH':str(binaries)+':'+os.environ['PATH'],
            'FAKE_ROOT':str(self.root),'FAKE_HEAD':str(self.head),'FAKE_LOG':str(self.log),
            'FAKE_CANDIDATE':CANDIDATE,'FAKE_ARCHIVE':str(self.archive),
            'FAKE_BUILD_FAIL':'0','FAKE_EXTRA':'','FAKE_CONTROL':'0','NIU_AUTO_REFRESH':'1','FAKE_STATE':str(self.state),'FAKE_STOP_FAIL':'0','FAKE_STILL_RUNNING':'0'}
    def tearDown(self):self.tmp.cleanup()
    def invoke(self,*args,**kw):
        return subprocess.run(['bash',str(kw.pop('script',SCRIPT)),*args],cwd=self.root,
                              env=dict(self.env,**kw),capture_output=True,text=True,timeout=20)
    def test_upgrade_private_backup_and_code_only_rollback(self):
        r=self.invoke('--upgrade',CANDIDATE)
        self.assertEqual(r.returncode,0,r.stdout+r.stderr)
        self.assertEqual(self.head.read_text().strip(),CANDIDATE)
        backups=list((self.root/'backups').glob('motodash-rc7.4.*'))
        self.assertEqual(len(backups),1)
        b=backups[0];self.assertEqual(b.stat().st_mode&0o777,0o700)
        snapshot=b/'state-private.tar';self.assertEqual(snapshot.stat().st_mode&0o777,0o600)
        with tarfile.open(snapshot) as tar:
            self.assertEqual(tar.extractfile('data/auth-cache.json').read(),b'synthetic-auth')
        self.assertNotIn('synthetic-auth',r.stdout+r.stderr)
        (self.root/'data/niu.db').write_text('new-unresolved-receipt')
        rr=self.invoke('--rollback',str(b),script=b/'rollback.sh')
        self.assertEqual(rr.returncode,0,rr.stdout+rr.stderr)
        self.assertEqual(self.head.read_text().strip(),BASE)
        self.assertEqual((self.root/'data/niu.db').read_text(),'new-unresolved-receipt')
        log=self.log.read_text()
        self.assertIn('docker stop --time 20',log)
        self.assertIn('up -d --no-build --force-recreate niu refresh=0',log)
        self.assertNotIn('compose.dash-control.yaml',log)
    def test_existing_control_overlay_and_tokens_preserved_then_rollback_current_data(self):
        active=','+str(self.root/'compose.dash-control.yaml')
        token_dir=self.root/'config/dash-control-tokens';token_dir.mkdir(mode=0o700)
        token=token_dir/('a'*64+'.token');token.write_text('synthetic-control-token');token.chmod(0o600)
        r=self.invoke('--upgrade',CANDIDATE,FAKE_EXTRA=active,FAKE_CONTROL='1')
        self.assertEqual(r.returncode,0,r.stdout+r.stderr)
        b=list((self.root/'backups').glob('motodash-rc7.4.*'))[0]
        self.assertEqual((b/'control-overlay').read_text().strip(),'1')
        self.assertEqual(token.read_text(),'synthetic-control-token')
        self.assertNotIn('synthetic-control-token',r.stdout+r.stderr)
        self.assertIn('-f compose.dash-control.yaml up -d --no-build --force-recreate niu',self.log.read_text())
        (self.root/'data/niu.db').write_text('new-unresolved-receipt')
        # Explicit later disablement must not be undone by rollback.
        self.log.write_text('')
        rr=self.invoke('--rollback',str(b),script=b/'rollback.sh',FAKE_EXTRA='',FAKE_CONTROL='0')
        self.assertEqual(rr.returncode,0,rr.stdout+rr.stderr)
        self.assertEqual(self.head.read_text().strip(),BASE)
        self.assertEqual((self.root/'data/niu.db').read_text(),'new-unresolved-receipt')
        self.assertEqual(token.read_text(),'synthetic-control-token')
        self.assertNotIn('-f compose.dash-control.yaml up',self.log.read_text())
    def test_control_overlay_environment_disagreement_fails_before_stop(self):
        active=','+str(self.root/'compose.dash-control.yaml')
        r=self.invoke('--upgrade',CANDIDATE,FAKE_EXTRA=active,FAKE_CONTROL='0')
        self.assertNotEqual(r.returncode,0);self.assertNotIn('docker stop --time 20',self.log.read_text())
    def test_stop_timeout_or_running_state_never_backups_or_restarts(self):
        for setting in ('FAKE_STOP_FAIL','FAKE_STILL_RUNNING'):
            self.state.write_text('true\n');self.log.write_text('')
            r=self.invoke('--upgrade',CANDIDATE,**{setting:'1'})
            self.assertNotEqual(r.returncode,0,r.stdout+r.stderr)
            self.assertEqual(self.head.read_text().strip(),BASE)
            self.assertEqual(self.state.read_text().strip(),'true')
            self.assertIn('docker stop --time 20',self.log.read_text())
            self.assertNotIn('up -d --no-build',self.log.read_text())
            self.assertFalse(any((self.root/'backups').glob('*/state-private.tar')))
    def test_failed_build_restores_old_code_image_without_rewriting_state(self):
        r=self.invoke('--upgrade',CANDIDATE,FAKE_BUILD_FAIL='1')
        self.assertNotEqual(r.returncode,0)
        self.assertEqual(self.head.read_text().strip(),BASE)
        self.assertEqual((self.root/'data/niu.db').read_text(),'synthetic-db')
        self.assertIn('docker image tag',self.log.read_text())
        self.assertIn('up -d --no-build --force-recreate niu refresh=0',self.log.read_text())
    def test_unexpected_source_or_compose_override_stops_safely(self):
        self.head.write_text('b'*40+'\n')
        r=self.invoke('--upgrade',CANDIDATE)
        self.assertNotEqual(r.returncode,0)
        self.assertNotIn('docker stop --time 20',self.log.read_text())
        self.head.write_text(BASE+'\n')
        r=self.invoke('--upgrade',CANDIDATE,FAKE_EXTRA=',/etc/other.yaml')
        self.assertNotEqual(r.returncode,0)
        self.assertNotIn('docker stop --time 20',self.log.read_text())
