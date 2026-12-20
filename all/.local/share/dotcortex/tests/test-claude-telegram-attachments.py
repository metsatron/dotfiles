#!/usr/bin/env python3
"""Provider-free actual extracted producer/handler + native FS + hook tests.
No plugin import, bot startup, credentials, real file IDs or network.
"""
import base64
import contextlib
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[5]
ORG = REPO / 'agents-hooks-telegram-attachments.org'
ASSETS = REPO / 'all/.local/share/dotcortex/telegram-attachments'
ENGINE = REPO / 'all/.local/lib/dotcortex/claude_approval_kikin.py'
APPLIER = REPO / 'all/.local/bin/claude-telegram-attachment-patch'
SCRIPT = Path(__file__).resolve()
BUN = shutil.which('bun')

PLUGIN_PREFIX = r"""import {randomBytes} from 'node:crypto';
import {join} from 'node:path';
import {homedir} from 'node:os';
import {execFileSync} from 'node:child_process';
import {createInterface} from 'node:readline';
import {mkdirSync,writeFileSync,readFileSync,renameSync,symlinkSync,openSync,fstatSync,constants as fsConstants} from 'node:fs';
const STATE_DIR=process.env.TELEGRAM_STATE_DIR;
const INBOX_DIR=join(STATE_DIR,'inbox');
const TOKEN='synthetic-no-network';
const PERMISSION_REPLY_RE=/^NEVER_MATCH_SYNTHETIC$/;
let apiIds=[],mode='normal',notifications=[],lastArgs,payload;
let callTool,listTools;
const ListToolsRequestSchema='list',CallToolRequestSchema='call';
const access={dmPolicy:'allowlist',allowFrom:['101'],groups:{},pending:{}};
function loadAccess(){return access}
function pruneExpired(){return false}
function saveAccess(){throw new Error('unexpected access write')}
function isMentioned(){return false}
const bot={api:{sendChatAction:async()=>{},setMessageReaction:async()=>{},
  getFile:async(id)=>{apiIds.push(id); if(mode==='get-timeout') return new Promise(()=>{});
    return {file_path:mode==='url'?'https://fixture.invalid/x':'documents/fixture.bin',
    file_size:mode==='large-meta'?20971521:17};}}};
const mcp={setRequestHandler:(schema,handler)=>{if(schema==='list')listTools=handler;else callTool=handler},
 notification:async v=>{if(mode==='notification-fail')throw new Error('fixture');notifications.push(v)}};
const fetch=async (url,opts)=>{
  lastArgs=opts;
  if(mode==='fetch-timeout')return new Promise(()=>{});
  const body=mode==='large-stream'?new Uint8Array(20971521):payload??Buffer.from('synthetic payload');
  return {ok:mode!=='http-error',headers:{get:()=>mode==='large-header'?'20971521':null},
    body:{getReader:()=>{let sent=false;return {cancel:async()=>{},read:async()=>{
      if(mode==='stream-timeout')return new Promise(()=>{});
      if(mode==='parent-race'&&!sent){renameSync(INBOX_DIR,INBOX_DIR+'-moved');symlinkSync(process.env.RACE_TARGET,INBOX_DIR)}
      if(sent)return {done:true};sent=true;return {done:false,value:body};}}}}};};
// Tests shorten ONLY the extracted deadline, without replacing native timers.
const nativeSetTimeout=globalThis.setTimeout;
const setTimeout=(fn,ms)=>nativeSetTimeout(fn,ms===30000?25:ms);
"""
PLUGIN_SUFFIX=r"""
console.log(JSON.stringify({ready:true,attachmentReady}));
for await(const line of createInterface({input:process.stdin})){
  const request=JSON.parse(line);mode=request.mode??'normal';
  payload=request.bytes?Buffer.from(request.bytes,'base64'):undefined;
  try{
    let out;
    if(request.op==='incoming'){
      const c={from:{id:request.sender??101},chat:{id:request.chat??101,type:'private'},
        message:{message_id:request.message??202,date:1},reply:async()=>{}};
      await handleInbound(c,'synthetic message',undefined,{kind:'document',file_id:request.id??'SyntheticAttachment_123',size:request.size??17});
      out={notifications:notifications.length,attachment:notifications.at(-1)?.params?.meta?.attachment_file_id??null};
    }else if(request.op==='download'){
      out=await callTool({params:{name:'download_attachment',arguments:request.args}});
      if(out.isError)throw new Error(out.content[0].text);
    }else if(request.op==='read')out=await callTool({params:{name:'read_attachment',arguments:request.args}});
    else if(request.op==='tools')out=await listTools();
    else throw new Error('unknown fixture op');
    console.log(JSON.stringify({ok:true,out,apiIds,fetchOptions:lastArgs?{redirect:lastArgs.redirect,signal:!!lastArgs.signal}:null}));
  }catch(e){console.log(JSON.stringify({ok:false,error:String(e.message),apiIds}));}
}
"""

def extract_plugin(source):
    custody=source.split('// DOTCORTEX_ATTACHMENT_CUSTODY_BEGIN',1)[1].split('// DOTCORTEX_ATTACHMENT_CUSTODY_END',1)[0]
    handlers=source.split('mcp.setRequestHandler(ListToolsRequestSchema',1)[1].split('await mcp.connect(',1)[0]
    handlers='mcp.setRequestHandler(ListToolsRequestSchema'+handlers
    gate=source.split('function gate(ctx: Context): GateResult {',1)[1].split('// Like gate()',1)[0]
    inbound=source.split('async function handleInbound(',1)[1].split('// Without this, any throw',1)[0]
    return (PLUGIN_PREFIX+custody+'\nfunction gate(ctx: any): any {'+gate+
            '\nasync function handleInbound('+inbound+'\n'+handlers+'\n'+PLUGIN_SUFFIX)

class ImageSuffixTests(unittest.TestCase):
    # Pure checks of the custody helper's naming; no plugin fixture needed.
    @classmethod
    def setUpClass(cls):
        spec=importlib.util.spec_from_file_location('image_suffix_custody',ASSETS/'custody.py')
        cls.c=importlib.util.module_from_spec(spec);spec.loader.exec_module(cls.c)
    def test_image_suffix_comes_only_from_magic_bytes(self):
        s=self.c.image_suffix
        self.assertEqual(s(b'\xff\xd8\xff\xe0'+b'x'*20),'.jpg')
        self.assertEqual(s(b'\x89PNG\r\n\x1a\n'+b'x'*20),'.png')
        self.assertEqual(s(b'GIF89a'+b'x'*20),'.gif')
        self.assertEqual(s(b'GIF87a'+b'x'*20),'.gif')
        self.assertEqual(s(b'RIFF\x00\x00\x00\x00WEBPVP8 '),'.webp')
        self.assertEqual(s(b'RIFF\x00\x00\x00\x00WAVEfmt '),'.bin')  # RIFF that is not WebP
        self.assertEqual(s(b'RIFF\x00\x00\x00\x00WEB'),'.bin')       # short buffer
        self.assertEqual(s(b'synthetic payload'),'.bin')
        self.assertEqual(s(b''),'.bin')
    def test_stored_name_rejects_every_other_spelling(self):
        ok='attachment-'+'a'*48
        for good in ('.bin','.jpg','.png','.gif','.webp'):
            self.assertTrue(self.c.STORED_NAME.fullmatch(ok+good),good)
        for bad in (ok+'.jpeg',ok+'.JPG',ok+'.png.exe',ok+'.jpg.png','attachment-'+'a'*47+'.jpg',ok+'.jpg\n','x'+ok+'.jpg'):
            self.assertIsNone(self.c.STORED_NAME.fullmatch(bad),bad)

class CustodyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root=Path(os.environ['ATTACHMENT_TEST_ROOT'])
        cls.source=Path(os.environ['ATTACHMENT_PATCHED_SOURCE']).read_text()
        cls.fixture=cls.root/'extracted.ts'
        cls.fixture.write_text(extract_plugin(cls.source))
        spec=importlib.util.spec_from_file_location('test_custody',ASSETS/'custody.py')
        cls.c=importlib.util.module_from_spec(spec);spec.loader.exec_module(cls.c)
        spec=importlib.util.spec_from_file_location('test_approval',ENGINE)
        cls.e=importlib.util.module_from_spec(spec);spec.loader.exec_module(cls.e)
        cls.manifest=cls.e._load_manifest(json.loads((REPO/'all/.config/dotcortex/claude-approval-canary.kikin.v1.json').read_text()))
        cls.manifest['decider']['enabled']=False
        cls.manifest['roots']=(str(cls.root),)
        cls.manifest['scratch_roots']=()
        cls.manifest['gate_inversion']={'enabled':False,'present_refusal':'deny'}
        for ent in cls.manifest['entries'].values():ent['enabled']=False
    def setUp(self):
        self.state=self.root/self._testMethodName
        self.state.mkdir(mode=0o770)
        os.chmod(self.state,0o770) # group-writable ancestor is intentionally valid
        self.env={**os.environ,'TELEGRAM_STATE_DIR':str(self.state),'RACE_TARGET':str(self.root/'race-neighbor')}
        (self.root/'race-neighbor').mkdir(exist_ok=True)
        self.start()
    def start(self, expected=True):
        self.plugin=subprocess.Popen([BUN,str(self.fixture)],env=self.env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        self.addCleanup(self.stop)
        first=json.loads(self.plugin.stdout.readline())
        self.assertEqual(first['attachmentReady'],expected,first)
    def stop(self):
        if self.plugin.poll() is None:
            self.plugin.stdin.close()
            self.plugin.wait(timeout=10)
        self.plugin.stdout.close();self.plugin.stderr.close()
    def call(self,op,**data):
        self.plugin.stdin.write(json.dumps({'op':op,**data})+'\n');self.plugin.stdin.flush()
        result=json.loads(self.plugin.stdout.readline())
        # Optional installed SDK witness; validates actual handler results, not
        # a fabricated response. Set ATTACHMENT_MCP_TYPES to installed types.js.
        types=os.environ.get('ATTACHMENT_MCP_TYPES')
        if types and result.get('ok') and op in ('read','download','tools'):
            schema='ListToolsResultSchema' if op=='tools' else 'CallToolResultSchema'
            code=('import {'+schema+' as schema} from '+json.dumps(types)+';'
                  'const result=JSON.parse(await Bun.stdin.text());schema.parse(result);')
            subprocess.run([BUN,'-e',code],input=json.dumps(result['out']),text=True,capture_output=True,check=True)
        return result
    def event(self,args=None,tool=None,sid='synthetic_session'):
        return {'hook_event_name':'PermissionRequest','tool_name':tool or self.c.DOWNLOAD,
                'tool_input':args or {'file_id':'SyntheticAttachment_123'},'session_id':sid,'cwd':str(self.root)}
    def decision(self,event):
        # Native owner is this real copied interpreter, not a mocked PID/JSON.
        return self.e._decide_request(event,self.manifest)
    def grant(self):
        self.assertTrue(self.call('incoming')['ok'])
        self.assertEqual(self.decision(self.event()),(True,'telegram_attachment_download'))
    def download(self):
        self.grant()
        result=self.call('download',args={'file_id':'SyntheticAttachment_123'})
        self.assertTrue(result['ok'],result)
        # Internal descriptor spelling is ONLY a filesystem adversary fixture;
        # the public MCP download response deliberately returns no path.
        reg=self.c.registry()
        try:index=reg.read(self.c.key(self.c.owner()))
        finally:reg.close()
        proof=self.c.generation(index['state'],index['nonce'])
        try:record=proof.read(index['nonce']+'.json')
        finally:proof.close()
        path=Path(record['anchor'])/list(record['files'])[-1]
        return path,result
    def read_event(self,**extra):
        return self.event({'file_id':'SyntheticAttachment_123',**extra},self.c.READ)
    def read(self,**extra):
        return self.call('read',args={'file_id':'SyntheticAttachment_123',**extra})
    def mutate(self,fn):
        reg=self.c.registry();o=self.c.owner()
        try:index=reg.read(self.c.key(o))
        finally:reg.close()
        proof=self.c.generation(index['state'],index['nonce'])
        try:
            r=proof.read(index['nonce']+'.json');fn(r);proof.write(index['nonce']+'.json',r,True)
        finally:proof.close()
    def test_an_image_round_trips_through_verified_bytes(self):
        jpeg=b'\xff\xd8\xff\xe0\x00\x10JFIF'+bytes(range(256))
        self.grant()
        result=self.call('download',args={'file_id':'SyntheticAttachment_123'},bytes=base64.b64encode(jpeg).decode())
        self.assertTrue(result['ok'],result)
        reg=self.c.registry()
        try:index=reg.read(self.c.key(self.c.owner()))
        finally:reg.close()
        proof=self.c.generation(index['state'],index['nonce'])
        try:record=proof.read(index['nonce']+'.json')
        finally:proof.close()
        name=list(record['files'])[-1]
        self.assertTrue(name.endswith('.jpg'),name)
        self.assertEqual(self.c.verified_bytes(index,record,'SyntheticAttachment_123'),jpeg)
    def test_native_incoming_download_read_chain(self):
        path,result=self.download()
        self.assertEqual(path.read_bytes(),b'synthetic payload')
        self.assertEqual(path.stat().st_mode & 0o777,0o600)
        self.assertEqual(result['apiIds'],['SyntheticAttachment_123'])
        self.assertEqual(result['fetchOptions'],{'redirect':'error','signal':True})
        event=self.read_event()
        self.assertEqual(self.decision(event),(True,'telegram_attachment_read'))
        self.assertEqual(self.e.classify(event,self.manifest),(True,'telegram_attachment_read'))
        self.assertEqual(self.read()['out'],{'content':[{'type':'text','text':'synthetic payload'}]})
        self.assertNotIn('/proc/',result['out']['content'][0]['text'])
        self.assertFalse(self.decision(self.event({'file_path':str(path)},'Read'))[0])
    def test_mcp_read_exact_schema_and_provenance(self):
        tools=self.call('tools')['out']['tools']
        schema=next(t['inputSchema'] for t in tools if t['name']=='read_attachment')
        self.assertEqual(schema['required'],['file_id'])
        self.assertEqual(set(schema['properties']),{'file_id'})
        self.assertIs(schema['additionalProperties'],False)
        self.assertTrue(self.read()['out']['isError']) # no receipt/download
        self.download()
        for extra in ({'path':'/fixture'}, {'url':'https://fixture.invalid'},
                      {'owner':self.c.owner()}, {'session_id':'synthetic_session'},
                      {'authorized':True}):
            with self.subTest(extra=extra):
                self.assertFalse(self.decision(self.read_event(**extra))[0])
                self.assertTrue(self.read(**extra)['out']['isError'])
        self.assertFalse(self.decision(self.event({'file_id':'SyntheticAttachment_123'},self.c.READ,sid='foreign'))[0])
        self.assertTrue(self.call('read',args={'file_id':'UnknownSynthetic'})['out']['isError'])
        self.mutate(lambda r:r['files'][next(iter(r['files']))].update(at=0))
        self.assertFalse(self.decision(self.read_event())[0])
        self.assertTrue(self.read()['out']['isError'])

    def test_mcp_markdown_text_and_truthful_format_limits(self):
        import base64
        self.grant()
        samples=[(b'# Synthetic Markdown\n\nTrusted transport, untrusted content.\n',True),
                 (b'\x89PNG\r\n\x1a\n'+b'fixture',False),
                 (b'\xff\xd8\xff'+b'fixture',False),
                 (b'%PDF-1.4\nfixture',False), (b'abc\x00binary',False),
                 (b'\xffinvalid-utf8',False), (b'a'*(256*1024+1),False)]
        for raw,allowed in samples:
            with self.subTest(prefix=raw[:12],allowed=allowed):
                out=self.call('download',args={'file_id':'SyntheticAttachment_123'},bytes=base64.b64encode(raw).decode())
                self.assertTrue(out['ok'],out)
                result=self.read()['out']
                self.assertEqual(not result.get('isError',False),allowed,result)
                if allowed:self.assertEqual(result['content'][0],{'type':'text','text':raw.decode()})
                else:self.assertIn('UTF-8 text up to 256 KiB',result['content'][0]['text'])

    def test_unproven_id_and_extra_arguments_no_api_calls(self):
        for args in ({'file_id':'UnknownSynthetic'},{'file_id':'https://fixture.invalid'},
                     {'file_id':'../escape'},{'file_id':'x'*257},{'file_id':None},
                     {'file_id':'SyntheticAttachment_123','authorized':True},
                     {'file_id':'SyntheticAttachment_123','url':'https://fixture.invalid'},
                     {'file_id':'SyntheticAttachment_123','path':'/fixture'},[],{}):
            with self.subTest(args=args):
                result=self.call('download',args=args)
                self.assertFalse(result['ok'],result);self.assertEqual(result['apiIds'],[])
                self.assertFalse(self.decision(self.event(args))[0])
    def test_foreign_sender_and_chat_no_provenance(self):
        for sender,chat in ((303,101),(303,303),(101,303)):
            self.call('incoming',sender=sender,chat=chat,id='ForeignSynthetic')
            self.assertFalse(self.decision(self.event({'file_id':'ForeignSynthetic'}))[0])
        self.assertEqual(self.call('download',args={'file_id':'ForeignSynthetic'})['apiIds'],[])
    def test_foreign_session_expired_and_restart_stale(self):
        self.grant()
        self.assertFalse(self.decision(self.event(sid='foreign_session'))[0])
        self.mutate(lambda r:r['receipts']['SyntheticAttachment_123'].update(at=0))
        self.assertFalse(self.decision(self.event())[0])
        self.assertFalse(self.call('download',args={'file_id':'SyntheticAttachment_123'})['ok'])
        self.stop();self.start()
        self.assertFalse(self.decision(self.event())[0])
        self.assertFalse(self.call('download',args={'file_id':'SyntheticAttachment_123'})['ok'])
    def test_neighbors_write_edit_extra_read_arguments_denied(self):
        path,_=self.download()
        neighbor=self.state/'access.json';neighbor.write_text('{}')
        other=self.state/'inbox'/'attachment-012345678901234567890123456789012345678901234567.bin'
        other.write_text('unproven synthetic bytes');other.chmod(0o600)
        for raw in (str(neighbor),str(self.state/'.env'),str(other),str(path.parent/'..'/'access.json')):
            self.assertFalse(self.decision(self.event({'file_path':raw},'Read'))[0],raw)
        alias=self.root/'channel-alias';alias.symlink_to(self.state,target_is_directory=True)
        protected={**self.manifest,'entries':{k:{**v,'enabled':True} if k=='local_read' else v
                   for k,v in self.manifest['entries'].items()}}
        commands=('cat '+str(neighbor), 'cat "'+str(neighbor)+'"',
                  'cat '+str(path.parent/'..'/'access.json'),
                  'cat '+str(alias/'access.json'), 'cat access.json')
        for command in commands:
            event=self.event({'command':command},'Bash')
            if command=='cat access.json':event['cwd']=str(self.state)
            for check in (self.e.classify,self.e._decide_request):
                self.assertEqual(check(event,protected),(False,'true_floor'),command)
        # A same-prefix sibling is unrelated ordinary work, not channel state.
        sibling=Path(str(self.state)+'-unrelated');sibling.mkdir()
        ordinary=sibling/'notes.txt';ordinary.write_text('ordinary synthetic work')
        for check in (self.e.classify,self.e._decide_request):
            self.assertIsNone(self.e._telegram_attachment_policy(
                self.event({'command':'cat '+str(ordinary)},'Bash'),protected))
            self.assertTrue(check(self.event({'command':'cat '+str(ordinary)},'Bash'),protected)[0])
        for tool in ('Write','Edit'):
            self.assertFalse(self.decision(self.event({'file_path':str(path)},tool))[0])
        self.assertFalse(self.decision(self.event({'file_path':str(path),'authorized':True},'Read'))[0])
    def test_symlink_hardlink_special_and_tamper_read_denied(self):
        path,_=self.download()
        original=path.read_bytes();path.unlink()
        neighbor=self.root/'neighbor';neighbor.write_bytes(original);neighbor.chmod(0o600)
        path.symlink_to(neighbor)
        self.assertFalse(self.decision(self.event({'file_path':str(path)},'Read'))[0])
        self.assertFalse(self.decision(self.read_event())[0])
        self.assertTrue(self.read()['out']['isError'])
        path.unlink();os.link(neighbor,path)
        self.assertFalse(self.decision(self.event({'file_path':str(path)},'Read'))[0])
        self.assertFalse(self.decision(self.read_event())[0])
        self.assertTrue(self.read()['out']['isError'])
        path.unlink();os.mkfifo(path,0o600)
        self.assertFalse(self.decision(self.event({'file_path':str(path)},'Read'))[0])
        self.assertFalse(self.decision(self.read_event())[0])
        self.assertTrue(self.read()['out']['isError'])
        path.unlink();path.write_bytes(b'changed synthetic');path.chmod(0o600)
        self.assertFalse(self.decision(self.event({'file_path':str(path)},'Read'))[0])
        self.assertFalse(self.decision(self.read_event())[0])
        self.assertTrue(self.read()['out']['isError'])
    def test_stream_metadata_header_bounds_urls_timeouts(self):
        self.grant()
        for mode in ('large-meta','large-header','large-stream','url','http-error','get-timeout','fetch-timeout','stream-timeout'):
            with self.subTest(mode=mode):
                result=self.call('download',args={'file_id':'SyntheticAttachment_123'},mode=mode)
                self.assertFalse(result['ok'],result)
        self.assertEqual(list((self.state/'inbox').glob('attachment-*')),[])
    def test_mcp_read_rechecks_after_approval_parent_rename(self):
        path,_=self.download()
        self.assertTrue(self.decision(self.read_event())[0])
        inbox=self.state/'inbox'
        inbox.rename(self.state/'inbox-moved')
        inbox.symlink_to(self.root/'race-neighbor')
        self.assertFalse(self.decision(self.read_event())[0])
        self.assertTrue(self.read()['out']['isError'])
        self.assertEqual(list((self.root/'race-neighbor').iterdir()),[])

    def test_parent_race_refused_without_neighbor_write(self):
        self.grant()
        result=self.call('download',args={'file_id':'SyntheticAttachment_123'},mode='parent-race')
        self.assertFalse(result['ok'],result)
        self.assertEqual(list((self.root/'race-neighbor').iterdir()),[])
    def test_exclusive_collision_symlink_and_hardlink_no_clobber(self):
        self.grant()
        # Real native store with deterministic entropy ONLY inside this helper
        # test process; producer identity parent is explicitly pinned to this
        # fixture parent for this isolated helper unit, not production behavior.
        inbox=self.c.Directory(str(self.state/'inbox'))
        try:
            neighbor=self.root/'collision-neighbor';neighbor.write_text('keep');neighbor.chmod(0o600)
            name='attachment-'+'a'*48+'.bin'
            target=self.state/'inbox'/name
            for kind in ('symlink','hardlink','regular','fifo'):
                if kind=='symlink':target.symlink_to(neighbor)
                elif kind=='hardlink':os.link(neighbor,target)
                elif kind=='regular':target.write_text('keep');target.chmod(0o600)
                else:os.mkfifo(target,0o600)
                with self.assertRaises(OSError):inbox.regular(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL)
                self.assertEqual(neighbor.read_text(),'keep');target.unlink()
        finally:inbox.close()
    def test_actual_handler_collision_cannot_follow_upstream_destination_symlink(self):
        self.grant()
        helper=Path.home()/'.local/share/dotcortex/telegram-attachments/custody.py'
        original=helper.read_text()
        # Fixture-only deterministic entropy runs the actual Python store below
        # the actual extracted JS handler. No production test flag is added.
        wrapper='import secrets; secrets.token_hex=lambda n: "a"*(n*2)\nexec(compile('+repr(original)+',"custody.py","exec"))\n'
        neighbor=self.root/'actual-handler-neighbor';neighbor.write_text('keep')
        target=self.state/'inbox'/('attachment-'+'a'*48+'.bin')
        helper.write_text(wrapper)
        try:
            for kind in ('symlink','hardlink','regular','fifo'):
                if kind=='symlink':target.symlink_to(neighbor)
                elif kind=='hardlink':os.link(neighbor,target)
                elif kind=='regular':target.write_text('keep');target.chmod(0o600)
                else:os.mkfifo(target,0o600)
                result=self.call('download',args={'file_id':'SyntheticAttachment_123'})
                self.assertFalse(result['ok'],result)
                self.assertEqual(neighbor.read_text(),'keep');target.unlink()
        finally:helper.write_text(original)

    def test_shared_or_symlink_inbox_disables_custody_without_chmod(self):
        self.stop()
        inbox=self.state/'inbox';os.chmod(inbox,0o775)
        self.start(expected=False)
        self.assertEqual(inbox.stat().st_mode&0o777,0o775)
        self.assertEqual(self.call('download',args={'file_id':'SyntheticAttachment_123'})['apiIds'],[])
        self.stop();inbox.rename(self.state/'old-inbox');inbox.symlink_to(self.root/'race-neighbor')
        self.start(expected=False)
        self.assertEqual(self.call('download',args={'file_id':'SyntheticAttachment_123'})['apiIds'],[])

    def test_native_hook_child_binds_real_owner_and_missing_owner_refuses(self):
        self.call('incoming')
        code=('import importlib.util,json,sys; s=importlib.util.spec_from_file_location("e",'+repr(str(ENGINE))+');'
              'e=importlib.util.module_from_spec(s);s.loader.exec_module(e);'
              'v=json.load(sys.stdin);print(json.dumps(e._decide_request(v["event"],v["manifest"])))')
        env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1'}
        p=subprocess.run(['/usr/bin/python3','-c',code],input=json.dumps({'event':self.event(),'manifest':self.manifest}),
                         env=env,text=True,capture_output=True,check=True)
        self.assertEqual(json.loads(p.stdout),[True,'telegram_attachment_download'])
        # A different configured executable inode is not this native owner.
        native=Path.home()/'.npm-global/bin/claude'
        replacement=native.with_name('other-owner');shutil.copy2('/usr/bin/true',replacement)
        native.rename(native.with_name('active-owner'));replacement.rename(native)
        try:self.assertFalse(self.decision(self.event())[0])
        finally:native.unlink();native.with_name('active-owner').rename(native)

    def test_failed_notification_revokes_receipt(self):
        self.call('incoming',mode='notification-fail')
        self.assertFalse(self.decision(self.event())[0])
        self.assertEqual(self.call('download',args={'file_id':'SyntheticAttachment_123'})['apiIds'],[])
    def test_oversized_incoming_receipt_refused(self):
        self.call('incoming',size=20971521)
        self.assertFalse(self.decision(self.event())[0])
    def test_custody_metadata_never_gains_read_or_shell_write_authority(self):
        reg=self.c.registry()
        try:
            path=reg.path+'/'+self.c.key(self.c.owner())
        finally:reg.close()
        for tool,args in [('Read',{'file_path':path}),('Write',{'file_path':path,'content':'fixture'}),
                          ('Bash',{'command':'cat '+path}),('Bash',{'command':'printf fixture > '+path})]:
            with self.subTest(tool=tool,args=args):
                self.assertFalse(self.decision(self.event(args,tool))[0])

    def test_no_native_owner_cannot_forge_registry(self):
        # This subprocess is still under native owner, so test another process
        # ancestry by asserting a caller-provided owner key cannot change it.
        actual=self.c.owner()
        self.assertNotEqual(actual,{'pid':1,'start':'0'})
        self.assertFalse(self.decision(self.event({'file_id':'UnknownSynthetic','owner':actual}))[0])

class NativeUpdateWindowTests(unittest.TestCase):
    """A Claude Code update leaves the native path dangling for a few seconds.

    owner() waits that out on a bounded backoff and only then runs the same
    identity check as before. A wait never accepts an unverified binary, never
    skips the check, and never retries a mismatch. Clock and sleep are injected,
    so none of these tests really waits."""
    @classmethod
    def setUpClass(cls):
        spec=importlib.util.spec_from_file_location('update_window_custody',ASSETS/'custody.py')
        cls.c=importlib.util.module_from_spec(spec);spec.loader.exec_module(cls.c)
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix='custody-update-')
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name)
        env=mock.patch.dict(os.environ,{'HOME':str(self.home)});env.start();self.addCleanup(env.stop)
        os.environ.pop(self.c.CLAUDE_WAIT_ENV,None)
        self.link=self.home/'.npm-global/bin/claude'
        self.link.parent.mkdir(parents=True)
        self.now=0.0;self.sleeps=[];self.on_sleep=None
    def clock(self):
        return self.now
    def sleep(self,seconds):
        self.sleeps.append(seconds);self.now+=seconds
        if self.on_sleep:self.on_sleep(len(self.sleeps))
    def point_at(self,target):
        if self.link.is_symlink():self.link.unlink()
        self.link.symlink_to(target)
    def owner(self,wait=None):
        err=io.StringIO()
        with contextlib.redirect_stderr(err):
            try:return self.c.owner(wait,self.clock,self.sleep),err.getvalue()
            finally:self.logged=err.getvalue()
    # This test process IS the native claude of the fixture HOME (see launch()).
    own_exe=staticmethod(lambda:os.path.realpath('/proc/self/exe'))

    def test_missing_for_two_tries_then_present_is_accepted(self):
        self.point_at(self.home/'not-yet-installed')
        def appear(n):
            if n==2:self.point_at(self.own_exe())
        self.on_sleep=appear
        item,log=self.owner()
        self.assertEqual(item['pid'],os.getpid())
        self.assertEqual(len(self.sleeps),2)
        lines=log.splitlines()
        self.assertEqual(len(lines),1,log) # exactly one line when it retried
        self.assertIn('claude binary was missing during update',lines[0])
        self.assertIn('2 retries',lines[0])
    def test_present_first_time_never_sleeps_or_logs(self):
        self.point_at(self.own_exe())
        item,log=self.owner()
        self.assertEqual(item['pid'],os.getpid())
        self.assertEqual((self.sleeps,log),([],''))
    def test_never_appears_fails_closed_after_the_bound_with_clear_message(self):
        self.point_at(self.home/'never')
        with self.assertRaises(FileNotFoundError) as caught:
            self.owner(wait=15.0)
        self.assertEqual(caught.exception.errno,errno.ENOENT)
        self.assertIn('claude binary missing during update, retried 15.0 s',str(caught.exception))
        self.assertAlmostEqual(sum(self.sleeps),15.0)
        self.assertEqual(self.now,15.0)
        self.assertLessEqual(max(self.sleeps),1.0)
        self.assertLess(len(self.sleeps),30)
    def test_zero_wait_is_the_old_single_attempt(self):
        with self.assertRaises(FileNotFoundError) as caught:
            self.owner(wait=0)
        self.assertEqual(self.sleeps,[])
        self.assertIn('retried 0.0 s',str(caught.exception))
    def test_wrong_identity_present_fails_at_once_without_retry(self):
        self.point_at('/usr/bin/true')
        with self.assertRaises(ValueError) as caught:
            self.owner()
        self.assertRegex(str(caught.exception),'attachment custody refused|no native Claude owner') # the ancestry walk's refusal
        self.assertEqual(self.sleeps,[])
    def test_binary_swapped_to_a_different_one_during_the_window_is_refused(self):
        self.point_at(self.home/'not-yet-installed')
        self.on_sleep=lambda n:self.point_at('/usr/bin/true') if n==1 else None
        with self.assertRaises(ValueError) as caught:
            self.owner()
        self.assertRegex(str(caught.exception),'attachment custody refused|no native Claude owner') # the ancestry walk's refusal
        self.assertEqual(len(self.sleeps),1) # waited for the path, never for identity
    def test_only_a_missing_path_is_retried(self):
        (self.home/'.npm-global/bin').rmdir()
        (self.home/'.npm-global/bin').write_text('a file where the directory belongs')
        with self.assertRaises(NotADirectoryError):
            self.owner()
        self.assertEqual(self.sleeps,[])
    def test_wait_from_environment_is_clamped(self):
        for value,want in (('2.5',2.5),('0',0.0),(' 7 ',7.0),('',15.0),('x',15.0),('-1',15.0),('61',15.0),('nan',15.0),('inf',15.0)):
            with mock.patch.dict(os.environ,{self.c.CLAUDE_WAIT_ENV:value}):
                self.assertEqual(self.c.claude_wait(),want,value)
        self.assertEqual(self.c.claude_wait(),15.0)
        self.point_at(self.home/'never')
        with mock.patch.dict(os.environ,{self.c.CLAUDE_WAIT_ENV:'3'}),self.assertRaises(FileNotFoundError):
            self.owner()
        self.assertAlmostEqual(sum(self.sleeps),3.0)
    def test_helper_cli_fails_closed_with_the_same_error_and_message(self):
        self.point_at(self.home/'never')
        p=subprocess.run([sys.executable,str(ASSETS/'custody.py'),'begin'],input=json.dumps({'state':str(self.home),'nonce':'a'*32}),
            env={**os.environ,self.c.CLAUDE_WAIT_ENV:'0.3'},text=True,capture_output=True)
        self.assertEqual(p.returncode,1)
        self.assertEqual(p.stdout,'')
        self.assertIn('attachment custody refused: FileNotFoundError:',p.stderr)
        self.assertIn('claude binary missing during update, retried 0.',p.stderr)
    def test_plugin_helper_timeout_outlasts_the_owner_wait(self):
        # The patched plugin kills custody.py after its execFileSync timeout; a
        # wait longer than that would be cut off silently, without the clear message.
        found=re.search(r"execFileSync\('/usr/bin/python3'.*?timeout: (\d+)",(ASSETS/'0001-custody.patch').read_text(),re.S)
        self.assertIsNotNone(found)
        self.assertGreater(int(found.group(1)),self.c.CLAUDE_WAIT*1000+2000)
    def test_registry_lock_is_never_held_while_waiting_for_the_owner(self):
        order=[]
        class Reg:
            def close(self):order.append('close')
        def owner():
            order.append('owner');raise FileNotFoundError(errno.ENOENT,'synthetic')
        def locked(reg):
            order.append('lock');return os.open('/dev/null',os.O_RDONLY)
        with mock.patch.object(self.c,'registry',lambda create=False:Reg()),mock.patch.object(self.c,'owner',owner),\
             mock.patch.object(self.c,'locked',locked),self.assertRaises(FileNotFoundError):
            self.c.with_record(lambda index,record:(True,False))
        self.assertEqual(order,['owner','close'])

class ApplierTests(unittest.TestCase):
    def test_optimization_never_overrides_unknown_drift(self):
        root=Path(os.environ['ATTACHMENT_TEST_ROOT'])
        for variant,flags,extra in (('normal',[],{}),('optimized',['-O'],{}),
                                   ('environment',[],{'PYTHONOPTIMIZE':'1'})):
            for rollback in (False,True):
                with self.subTest(variant=variant,rollback=rollback):
                    runtime=root/('unknown-'+variant+str(rollback));runtime.mkdir(mode=0o700)
                    for name in ('.mcp.json','package.json'):
                        shutil.copy2(ASSETS/'fixtures'/name,runtime/name)
                    target=runtime/'server.ts';unknown=b'// unknown synthetic drift\n'
                    target.write_bytes(unknown);target.chmod(0o640)
                    argv=[sys.executable,*flags,str(APPLIER),str(runtime),'--apply']
                    if rollback:argv.append('--rollback')
                    result=subprocess.run(argv,env={**os.environ,**extra},capture_output=True,text=True)
                    self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
                    self.assertEqual(target.read_bytes(),unknown)

    def test_all_applier_pins_survive_optimization(self):
        root=Path(os.environ['ATTACHMENT_TEST_ROOT'])
        for variant,flags,extra in (('normal',[],{}),('optimized',['-O'],{}),
                                   ('environment',[],{'PYTHONOPTIMIZE':'1'})):
            for rollback in (False,True):
                for fault in ('pristine','helper','metadata','series','permissions','concurrent'):
                    with self.subTest(variant=variant,rollback=rollback,fault=fault):
                        base=root/('pins-'+variant+str(rollback)+fault)
                        assets=base/'share/dotcortex/telegram-attachments'
                        shutil.copytree(ASSETS,assets)
                        applier=base/'bin/patch';applier.parent.mkdir()
                        applier.write_bytes(APPLIER.read_bytes())
                        runtime=base/'runtime';runtime.mkdir(mode=0o700)
                        for name in ('.mcp.json','package.json'):
                            shutil.copy2(ASSETS/'fixtures'/name,runtime/name)
                        target=runtime/'server.ts'
                        # Both operations have a legitimate transition available.
                        target.write_bytes(Path(os.environ['ATTACHMENT_PATCHED_SOURCE']).read_bytes()
                                           if rollback else (ASSETS/'server.ts.pristine').read_bytes())
                        target.chmod(0o640)
                        if fault=='pristine':(assets/'server.ts.pristine').write_text('// unknown fixture')
                        elif fault=='helper':(assets/'custody.py').write_text('# unknown fixture')
                        elif fault=='metadata':(runtime/'package.json').write_text('{}')
                        elif fault=='series':(assets/'0001-custody.patch').write_text('invalid fixture patch')
                        elif fault=='permissions':runtime.chmod(0o770)
                        argv=[sys.executable,*flags,str(applier),str(runtime),'--apply']
                        expected=target.read_bytes()
                        if rollback:argv.append('--rollback')
                        if fault=='concurrent':
                            # Inject an actual concurrent target mutation at the
                            # final recheck open, without changing production code.
                            code=('import os,runpy,sys; real=os.open; target='+repr(str(target))+'; count=0\n'
                                  'def opened(path,*a,**kw):\n'
                                  ' global count\n'
                                  ' if path=="server.ts":\n'
                                  '  count+=1\n'
                                  '  if count==2: open(target,"wb").write(b"concurrent fixture")\n'
                                  ' return real(path,*a,**kw)\n'
                                  'os.open=opened;sys.argv='+repr([str(applier),str(runtime),'--apply']+(['--rollback'] if rollback else []))+';runpy.run_path(sys.argv[0],run_name="__main__")')
                            argv=[sys.executable,*flags,'-c',code];expected=b'concurrent fixture'
                        result=subprocess.run(argv,env={**os.environ,**extra},capture_output=True,text=True)
                        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
                        self.assertEqual(target.read_bytes(),expected)

    def test_native_consumer_contract_is_not_procfd_read(self):
        source=Path(os.environ['ATTACHMENT_PATCHED_SOURCE']).read_text()
        self.assertIn("name: 'read_attachment'",source)
        self.assertIn("case 'read_attachment':",source)
        self.assertNotIn('then Read the returned path',source)
        self.assertNotIn('Returns the local file path ready to Read',source)

    def test_both_engines_idempotence_rollback_drift_and_permissions(self):
        root=Path(os.environ['ATTACHMENT_TEST_ROOT'])
        outputs=[]
        for engine in ('git','patch'):
            runtime=root/('runtime-'+engine);runtime.mkdir(mode=0o700)
            for name in ('.mcp.json','package.json'):
                shutil.copy2(ASSETS/'fixtures'/name,runtime/name)
            target=runtime/'server.ts';target.write_bytes((ASSETS/'server.ts.pristine').read_bytes());target.chmod(0o640)
            def run(*args,ok=True):
                p=subprocess.run([sys.executable,str(APPLIER),str(runtime),'--engine',engine,*args],capture_output=True,text=True)
                self.assertEqual(p.returncode==0,ok,p.stdout+p.stderr)
                return json.loads(p.stdout) if ok else None
            original=target.read_bytes()
            self.assertFalse(run()['changed']);self.assertEqual(target.read_bytes(),original)
            self.assertTrue(run('--apply')['changed']);outputs.append(target.read_bytes())
            self.assertEqual(target.stat().st_mode&0o777,0o640)
            self.assertFalse(run('--apply')['changed'])
            self.assertTrue(run('--rollback','--apply')['changed']);self.assertEqual(target.read_bytes(),original)
            target.write_bytes(original+b'// drift\n');before=target.read_bytes()
            run('--apply',ok=False);self.assertEqual(target.read_bytes(),before)
        self.assertEqual(*outputs)

class SourcePinConsistencyTests(unittest.TestCase):
    """Bind the org source, the emitted helper and the manifest pin.

    custody_sha256 is a hash of generated bytes stored inside other generated
    bytes. The applier compares the emitted helper against the emitted manifest,
    so a stale pin in the org source is invisible where it matters most: the pin
    check fails and reports 'custody helper drift' without naming the stale
    source. Only the tangle blocks can show that disagreement, so assert them.
    """
    def emitted(self,text,target):
        pattern=r'^#\+BEGIN_SRC [^\n]*:tangle '+re.escape(target)+r'[^\n]*\n(.*?)^#\+END_SRC'
        found=re.search(pattern,text,re.M|re.S)
        self.assertIsNotNone(found,target)
        return (found.group(1).rstrip('\n')+'\n').encode()

    def test_manifest_pin_binds_tangled_helper_bytes(self):
        text=ORG.read_text()
        helper=self.emitted(text,'all/.local/share/dotcortex/telegram-attachments/custody.py')
        manifest=self.emitted(text,'all/.local/share/dotcortex/telegram-attachments/manifest.json')
        # Tangle output must be what is tracked, or the pin describes a helper
        # nobody deploys.
        self.assertEqual(helper,(ASSETS/'custody.py').read_bytes())
        self.assertEqual(manifest,(ASSETS/'manifest.json').read_bytes())
        self.assertEqual(json.loads(manifest)['custody_sha256'],hashlib.sha256(helper).hexdigest())

    def test_pin_binding_is_discriminating(self):
        # A pin check that cannot fail is not a pin check: one changed byte in
        # the emitted helper must not match the manifest.
        helper=self.emitted(ORG.read_text(),'all/.local/share/dotcortex/telegram-attachments/custody.py')
        pin=json.loads(self.emitted(ORG.read_text(),'all/.local/share/dotcortex/telegram-attachments/manifest.json'))['custody_sha256']
        self.assertNotEqual(pin,hashlib.sha256(helper+b'# synthetic drift\n').hexdigest())

    def test_engine_pin_matches_the_same_helper_bytes(self):
        # The approval engine keeps a second copy of this hash and refuses an
        # 'unreviewed custody helper' when it is stale. Two copies of one hash
        # is how the pin drifted the first time, so bind them together.
        helper=self.emitted(ORG.read_text(),'all/.local/share/dotcortex/telegram-attachments/custody.py')
        digest=hashlib.sha256(helper).hexdigest()
        found=re.search(r"^TELEGRAM_CUSTODY_SHA256 = '([0-9a-f]{64})'$",ENGINE.read_text(),re.M)
        self.assertIsNotNone(found)
        self.assertEqual(found.group(1),digest)

def launch():
    scratch=os.environ.get('TMPDIR')
    with tempfile.TemporaryDirectory(prefix='telegram-native-',dir=scratch) as tmp:
        root=Path(tmp);home=root/'home';home.mkdir(mode=0o700)
        native=home/'.npm-global/bin/claude';native.parent.mkdir(parents=True)
        shutil.copy2('/usr/bin/python3',native)
        assets=home/'.local/share/dotcortex/telegram-attachments';assets.mkdir(parents=True)
        shutil.copy2(ASSETS/'custody.py',assets/'custody.py')
        stage=root/'compile';stage.mkdir();(stage/'server.ts').write_bytes((ASSETS/'server.ts.pristine').read_bytes())
        subprocess.run(['git','apply',str(ASSETS/'0001-custody.patch')],cwd=stage,check=True)
        env={**os.environ,'HOME':str(home),'ATTACHMENT_TEST_ROOT':str(root),
             'ATTACHMENT_PATCHED_SOURCE':str(stage/'server.ts'),'PYTHONDONTWRITEBYTECODE':'1'}
        result=subprocess.run([str(native),str(SCRIPT),'--native'],env=env)
        return result.returncode

if __name__=='__main__':
    if '--native' not in sys.argv:
        raise SystemExit(launch())
    sys.argv.remove('--native');unittest.main(verbosity=2)
