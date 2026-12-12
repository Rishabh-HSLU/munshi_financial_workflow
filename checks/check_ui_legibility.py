#!/usr/bin/env python3
"""Exercise the real local UI using Chrome/CDP; no provider calls or browser packages.

Run explicitly before human review. Evidence is replaced in reports/ui_legibility/.
The regular init gate runs the fast mocked tests, not Chrome.
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from checks.lint_gui_contract import F15A_HOOKS, F15B_HOOKS, F15C_HOOKS

OUT = ROOT / 'reports/ui_legibility'
DEFAULT_TB = ROOT / 'tests/fixtures/indian_trial_balance.xlsx'


def strict_enabled(catalog, feature="15a"):
    return any(str(f['id']) in {feature, "F" + feature} and f['passes'] is True for f in catalog)


def assess(trace, dom, strict, strict_f15b=False, strict_f15c=False, strict_audit=False):
    """Pure acceptance rules shared by live execution and offline regression tests."""
    checks = []

    def check(name, ok, fix):
        checks.append({'name': name, 'status': 'pass' if ok else 'fail', 'fix': fix})

    check('console', not trace['console_errors'], 'Fix console.error calls; inspect console_errors in trace.json.')
    check('exceptions', not trace['page_errors'], 'Fix uncaught page exceptions; inspect page_errors in trace.json.')
    check('http', not trace['http_errors'], 'Fix failed routes/assets; inspect HTTP status and URL in http_errors.')
    check('raw-json', not re.search(r'\{\s*"detail"\s*:', dom.get('text', '') + trace.get('initial_dom', {}).get('text', '')),
          'Render a readable user-facing error instead of a raw {"detail":...} response.')
    for hook in ('statement-pane', 'pdf-preview'):
        overlaps = []
        for phase, snapshot in (('initial', trace.get('initial_dom', {})), ('after-upload', dom)):
            pane = snapshot.get('hooks', {}).get(hook, {})
            if not pane.get('visible'):
                continue
            for footer in snapshot.get('footers', []):
                if (footer.get('visible') and
                        max(pane['left'], footer['left']) < min(pane['right'], footer['right']) and
                        max(pane['top'], footer['top']) < min(pane['bottom'], footer['bottom'])):
                    overlaps.append(f'{phase}: {footer["element"]}')
        check(f'footer-clear-{hook}', not overlaps,
              f'Keep #status and sticky/fixed footers clear of {hook}; reserve layout space. '
              f'Overlaps: {", ".join(overlaps) or "none"}.')
    if strict and dom.get('warm_stone'):
        # Warm-Stone shell (the shipped UI): element ids, not F15a hooks.
        # fileUploadInput is intentionally hidden (triggered via drop boxes),
        # so it is required to exist exactly once but not to be visible.
        for shell_id, item in dom.get('shell', {}).items():
            ok = item.get('count') == 1 and (shell_id == 'fileUploadInput' or item.get('visible'))
            check(f'warm-stone-{shell_id}', ok,
                  f'Expose the Warm-Stone shell element #{shell_id} exactly once.')
        check('warm-stone-rendered', bool(str(dom.get('text', '')).strip()),
              'Render the dashboard/workspace into #appRoot (upload boxes or jobs).')
    elif strict:
        hooks = dom.get('hooks', {})
        for hook, fix in F15A_HOOKS.items():
            item = hooks.get(hook, {})
            check(hook, item.get('count') == 1 and item.get('visible') and item.get('typed'),
                  f'{fix}; render it once, visibly, with the expected element type.')
        preview = hooks.get('pdf-preview', {})
        check('loaded-pdf', preview.get('loaded_pdf', False),
              'Load a successful application/pdf response or PDF Blob in the visible preview iframe.')
        left, right = hooks.get('statement-pane', {}), preview
        check('split-panes', left.get('right', float('inf')) <= right.get('left', -1),
              'Place the statement pane on the left and the PDF iframe on the right at desktop width.')
        check('refresh-label', hooks.get('refresh-pdf', {}).get('label') == 'Refresh PDF',
              'Label the PDF refresh button Refresh PDF.')
        check('auto-refresh-label', 'auto-refresh' in hooks.get('auto-refresh-pdf', {}).get('label', '').lower(),
              'Give the toggle a visible or accessible Auto-refresh label.')
    if strict_f15b:
        for hook in F15B_HOOKS:
            item = dom.get('hooks', {}).get(hook, {})
            check(hook, item.get('count') == 1 and item.get('visible') and item.get('typed'),
                  f'Expose one visible, correctly typed {hook} hook.')
        evidence = trace.get('f15b', {})
        for name in ('grouped-attention', 'refresh-click', 'auto-refresh-toggle', 'jump-to-line'):
            check(name, evidence.get(name) is True,
                  f'Complete F15b {name} behavior; inspect f15b evidence and UI_BLUEPRINT.md.')
    if strict_audit:
        evidence = trace.get('f15b_audit', {})
        for name in ('nested-review', 'ca-wording', 'tabindex', 'ingest-recovery'):
            check(name, evidence.get(name) is True, f'Complete F15b audit {name}; inspect audit evidence.')
    if strict_f15c:
        for hook in F15C_HOOKS:
            item = dom.get('hooks', {}).get(hook, {})
            check(hook, (item.get('count', 0) >= 1 if hook == 'edit-ledger' else item.get('count') == 1) and item.get('typed'), f'Expose real F15c {hook} markup.')
        for name in ('edit-controls', 'adjustment-cancel', 'adjustment-validation', 'adjustment-save'):
            check(name, trace.get('f15c', {}).get(name) is True, f'Complete Decision #4 {name}.')
    trace['dom_checks'] = checks
    trace['status'] = 'pass' if all(c['status'] == 'pass' for c in checks) else 'fail'
    return trace['status'] == 'pass'


class CDP:
    """Small RFC6455 localhost client: masked writes, fragmentation, ping and CDP events."""
    def __init__(self, url, trace):
        from urllib.parse import urlsplit
        parsed = urlsplit(url)
        if parsed.hostname not in {'127.0.0.1', 'localhost'} or parsed.scheme != 'ws':
            raise ValueError('CDP must use a localhost ws:// endpoint')
        self.sock = socket.create_connection((parsed.hostname, parsed.port), timeout=1)
        self.trace, self.sequence, self.buffer = trace, 0, b''
        key = base64.b64encode(os.urandom(16)).decode()
        request = (f'GET {parsed.path} HTTP/1.1\r\nHost: {parsed.netloc}\r\n'
                   f'Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n'
                   'Sec-WebSocket-Version: 13\r\n\r\n')
        self.sock.sendall(request.encode())
        while b'\r\n\r\n' not in self.buffer:
            self.buffer += self.sock.recv(4096)
        header, self.buffer = self.buffer.split(b'\r\n\r\n', 1)
        accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest())
        if b' 101 ' not in header or accept not in header:
            raise RuntimeError('Chrome rejected WebSocket upgrade')

    def read(self, size):
        while len(self.buffer) < size:
            data = self.sock.recv(65536)
            if not data:
                raise RuntimeError('Chrome closed CDP connection')
            self.buffer += data
        result, self.buffer = self.buffer[:size], self.buffer[size:]
        return result

    def send(self, payload, opcode=1):
        mask = os.urandom(4)
        size = len(payload)
        header = bytes([128 | opcode, 128 | (size if size < 126 else 126 if size < 65536 else 127)])
        if size >= 126:
            header += struct.pack('!H' if size < 65536 else '!Q', size)
        self.sock.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def receive(self):
        chunks = []
        while True:
            first, second = self.read(2)
            length = second & 127
            if length in {126, 127}:
                length = struct.unpack('!H' if length == 126 else '!Q', self.read(2 if length == 126 else 8))[0]
            mask = self.read(4) if second & 128 else None
            payload = self.read(length)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            opcode = first & 15
            if opcode == 8:
                raise RuntimeError('Chrome closed WebSocket')
            if opcode == 9:
                self.send(payload, 10)
                continue
            if opcode == 10:
                continue
            chunks.append(payload)
            if first & 128:
                return json.loads(b''.join(chunks))

    def event(self, message):
        method, params = message.get('method'), message.get('params', {})
        if method == 'Runtime.consoleAPICalled' and params.get('type') == 'error':
            self.trace['console_errors'].append(params)
        elif method == 'Runtime.exceptionThrown':
            self.trace['page_errors'].append(params)
        elif method == 'Network.responseReceived':
            response = params['response']
            self.trace['http_responses'].append(response)
            if response['status'] >= 400:
                self.trace['http_errors'].append(response)
        elif method == 'Network.loadingFailed':
            self.trace['http_errors'].append(params)

    def call(self, method, params=None, timeout=30):
        self.sequence += 1
        sequence = self.sequence
        self.send(json.dumps({'id': sequence, 'method': method, 'params': params or {}}).encode())
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                message = self.receive()
            except socket.timeout:
                continue
            self.event(message)
            if message.get('id') == sequence:
                if 'error' in message:
                    raise RuntimeError(f'{method}: {message["error"]}')
                return message.get('result', {})
        raise TimeoutError(f'CDP timeout: {method}')

    def js(self, expression):
        result = self.call('Runtime.evaluate', {'expression': expression, 'returnByValue': True, 'awaitPromise': True})
        if result.get('exceptionDetails'):
            raise RuntimeError(f'Browser automation: {result["exceptionDetails"]}')
        return result.get('result', {}).get('value')

    def wait(self, expression, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.js(expression):
                return
            time.sleep(.1)
        raise TimeoutError(f'UI did not become ready: {expression}. Inspect trace and screenshots; fix upload/compile handling.')

    def screenshot(self, name):
        result = self.call('Page.captureScreenshot', {'format': 'png', 'captureBeyondViewport': True})
        (OUT / name).write_bytes(base64.b64decode(result['data']))
        self.trace['screenshots'].append(str((OUT / name).relative_to(ROOT)))


DOM = r"""(() => {
 const box = e => { const r=e.getBoundingClientRect();
   return {left:r.left,right:r.right,top:r.top,bottom:r.bottom}; };
 const visible = e => { const r=e.getBoundingClientRect(), s=getComputedStyle(e);
   return r.width>0 && r.height>0 && s.display!=='none' && s.visibility==='visible' && Number(s.opacity)>0 && e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}); };
 const hooks={};
 for(const hook of HOOKS) {
   const matches=document.querySelectorAll(`[data-testid="${hook}"]`), e=matches[0];
   if(!e) continue;
   const tag=e.tagName.toLowerCase();
   const typed=F15BTAGS[hook]?F15BTAGS[hook].includes(tag):hook==='pdf-preview'?tag==='iframe':hook==='refresh-pdf'?tag==='button':
     hook==='auto-refresh-pdf'?((tag==='input'&&e.type==='checkbox')||e.getAttribute('role')==='switch'):
     ['div','section','main','article','aside','form','label','input'].includes(tag);
   const label=e.getAttribute('aria-label')||[...(e.labels||[])].map(x=>x.innerText).join(' ')||e.innerText||'';
   hooks[hook]={frame_loaded:window.__legibilityFrames?.get(e)===e.src,count:matches.length,visible:visible(e),typed,...box(e),label:label.trim(),src:e.src||'', loaded_pdf:false};
 }
 const footers=[...document.querySelectorAll('*')].filter(e => {
   const s=getComputedStyle(e);
   return e.id==='status' || (['sticky','fixed'].includes(s.position) &&
     (e.tagName==='FOOTER' || e.getAttribute('role')==='contentinfo' || s.bottom!=='auto'));
 }).map(e => ({element:e.id?'#'+e.id:e.tagName.toLowerCase(),visible:visible(e),...box(e)}));
 const shellIds=['appRoot','fileUploadInput','navDashboardBtn','navWorkspaceBtn','costPill'];
 const shell={};
 for(const id of shellIds){const matches=document.querySelectorAll('#'+id), e=matches[0];
   shell[id]=e?{count:matches.length,visible:visible(e),...box(e)}:{count:0,visible:false};}
 const warmStone=shellIds.every(id=>shell[id].count===1);
 return {text:document.body.innerText,hooks,footers,warm_stone:warmStone,shell};
})()""".replace('HOOKS', json.dumps(list(F15A_HOOKS) + list(F15B_HOOKS) + list(F15C_HOOKS))).replace('F15BTAGS', json.dumps({k: sorted(v) for k, v in (F15B_HOOKS | F15C_HOOKS).items()}))


def exercise_f15b(cdp, trace):
    """Drive real controls; accept only observed replacement, toggle and navigation."""
    evidence = trace['f15b'] = {}
    evidence['grouped-attention'] = cdp.js(r"""(() => {
      const root=document.querySelector('[data-testid=attention-list]');
      const visible=e=>!!e && e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}) && e.getBoundingClientRect().height>0;
      if(!visible(root)) return false;
      const groups=[...root.querySelectorAll('details,section,[role=group]')];
      return groups.length>0 && groups.every(g=> {
        const lists=[...g.querySelectorAll('ul,ol')];
        return visible(g) && (g.tagName!=='DETAILS'||g.open) && lists.length>0 && lists.every(l=> {
          const items=[...l.children].filter(e=>e.tagName==='LI');
          return visible(l) && items.length>0 && items.every(e=>visible(e) &&
            /what/i.test(e.innerText) && /why/i.test(e.innerText) &&
            [...e.querySelectorAll('a,button')].some(a=>visible(a)&&/1.click fix/i.test(a.innerText)));
        });
      });
    })()""")
    preview = "document.querySelector('[data-testid=pdf-preview]')"
    before = cdp.js(preview + '.src')
    cdp.js("document.querySelector('[data-testid=refresh-pdf]').click()")
    def wait_pdf(previous):
        cdp.wait(f"""(() => {{const e={preview}; return !!e.src && e.src!=={json.dumps(previous)} &&
          window.__legibilityFrames.get(e)===e.src;}})()""")
        return cdp.js(f"""(async () => {{const r=await fetch({preview}.src); return r.ok &&
          r.headers.get('content-type')?.split(';')[0]==='application/pdf' &&
          (await r.blob()).size>5 && (await (await fetch({preview}.src)).text()).startsWith('%PDF-');}})()""")
    evidence['refresh-click'] = wait_pdf(before)
    toggle = "document.querySelector('[data-testid=auto-refresh-pdf]')"
    checked = f"({toggle}.checked ?? ({toggle}.getAttribute('aria-checked')==='true'))"
    initially_off = cdp.js(checked) is False
    cdp.js(toggle + '.click()')
    on = cdp.js(checked) is True
    before = cdp.js(preview + '.src')
    cdp.js("""(() => {const e=document.querySelector('#entity-name');
      e.value+=' sensor'; e.dispatchEvent(new Event('change',{bubbles:true}));})()""")
    automatic_pdf = wait_pdf(before)
    cdp.js(toggle + '.click()')
    evidence['auto-refresh-toggle'] = initially_off and on and automatic_pdf and cdp.js(checked) is False
    evidence['jump-to-line'] = cdp.js(r"""(async () => {
      const root=document.querySelector('[data-testid=attention-list]');
      if(!root) return false;
      const controls=[...root.querySelectorAll('a[href^="#"],button[data-target]')];
      const onscreen=e=>{const r=e.getBoundingClientRect();return r.top>=0&&r.bottom<=innerHeight&&
        e.checkVisibility({checkVisibilityCSS:true});};
      const positions=()=>[window.scrollY,...[...document.querySelectorAll('*')].map(e=>e.scrollTop)];
      for(const control of controls) {
        const id=control.dataset.target || decodeURIComponent(control.hash.slice(1));
        const target=document.getElementById(id);
        if(!target || onscreen(target)) continue;
        control.scrollIntoView({block:'center'});
        if(onscreen(target)) continue;
        const before=positions(); control.click();
        await new Promise(r=>setTimeout(r,700));
        const after=positions();
        return onscreen(target) && (document.activeElement===target || target.contains(document.activeElement)) &&
          before.some((v,i)=>v!==after[i]);
      }
      return false;
    })()""")


def exercise_audit(cdp, trace, tb):
    """Inject a nested compile response, then drive failed and valid uploads."""
    evidence = trace['f15b_audit'] = {}
    evidence['nested-review'] = cdp.js(r"""(async () => {
      const result=await (await fetch('/compile',json(body()))).json();
      const name=tb.lines[0].account_name;
      const node={name,quarantine_reason:'Review nested allocation evidence',amounts:{cy:'0',py:null}};
      result.pending_ca_review={children:[{children:[{children:[node]}]}]};
      overrides[name]={...overrides[name],head:'Cash and cash equivalents',ca_approved:true};
      result.final_ready_reasons=[];result.warnings=[];suggestions=[];assumptions=[];
      attention(result);
      return document.querySelector('[data-testid=attention-list]').innerText.includes(node.quarantine_reason);
    })()""")
    evidence['ca-wording'] = cdp.js(r"""(() => {
      const text=document.querySelector('[data-testid=attention-list]').innerText;
      return !/\bF6\b|deterministic compiler|quarantine|abnormal_sign/i.test(text);
    })()""")
    cdp.js("document.querySelector('[data-testid=attention-list] a').click()")
    evidence['tabindex'] = cdp.js("document.activeElement.getAttribute('tabindex')==='-1'")
    # Exercise the actual ASGI route and retain its expected failure as evidence.
    evidence['ingest-recovery'] = cdp.js(r"""(async () => {
      const prior=JSON.stringify(body()), pdf=document.querySelector('[data-testid=pdf-preview]').src;
      await action(()=>upload(new File(['invalid'],'invalid.xlsx')));
      return JSON.stringify(body())===prior && document.querySelector('[data-testid=pdf-preview]').src===pdf && !document.querySelector('#pdf').disabled;
    })()""")
    cdp.js('new Promise(resolve => setTimeout(resolve, 250))')
    expected = [e for e in trace['http_errors'] if e.get('status') == 422 and e.get('url', '').endswith('/ingest')]
    evidence['ingest-recovery'] = evidence['ingest-recovery'] and len(expected) == 1
    trace.setdefault('expected_http_errors', []).extend(expected)
    trace['http_errors'] = [e for e in trace['http_errors'] if e not in expected]
    # Chrome reports an expected 422 as a resource console error too.
    trace['console_errors'] = [e for e in trace['console_errors'] if '422' not in str(e)]
    previous = cdp.js("document.querySelector('[data-testid=pdf-preview]').src")
    cdp.js("document.querySelector('input[type=file]').value=''")
    document = cdp.call('DOM.getDocument')['root']['nodeId']
    node = cdp.call('DOM.querySelector', {'nodeId': document, 'selector': 'input[type=file]'})['nodeId']
    cdp.call('DOM.setFileInputFiles', {'nodeId': node, 'files': [str(tb)]})
    cdp.wait("document.querySelector('[data-testid=pdf-preview]').src!==" + json.dumps(previous) + " && !document.querySelector('#pdf').disabled")


def exercise_f15c(cdp, trace):
    trace['f15c'] = cdp.js(r"""(async () => {
      const q=h=>document.querySelector(`[data-testid="${h}"]`);
      const visible=e=>!!e&&e.checkVisibility({checkVisibilityCSS:true});
      const pause=()=>new Promise(r=>setTimeout(r,500));
      const evidence={}; let edits=true;
      for(const hook of ['edit-fy','edit-entity','edit-layout','edit-ledger']) {
        const button=q(hook); if(!button){edits=false;continue;}
        button.click();await pause();
        const editor=document.getElementById(button.getAttribute('aria-controls'));
        edits=edits&&visible(editor)&&editor.contains(document.activeElement);
        document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
        edits=edits&&document.activeElement===button&&(hook!=='edit-ledger'||visible(editor));
      }
      evidence['edit-controls']=edits&&q('add-year-end-adjustment')?.innerText.trim()==='+ Year-End Adjustment';
      const before=JSON.stringify(body()), oldPreview=q('statement-pane').innerText;
      q('add-year-end-adjustment')?.click();await pause();
      if(!visible(q('adjustment-editor'))) return evidence;
      q('cancel-adjustment').click();await pause();
      evidence['adjustment-cancel']=JSON.stringify(body())===before&&!visible(q('adjustment-editor'));
      q('add-year-end-adjustment').click();await pause();
      const fill=(hook,value)=>{const e=q(hook);e.value=value;e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));};
      fill('adjustment-purpose','');fill('adjustment-lines','[]');q('save-adjustment').click();await pause();
      const blank=JSON.stringify(body())===before&&visible(q('adjustment-editor'));
      fill('adjustment-purpose','Accrue year-end audit fees');
      const type=document.querySelector('#journal-type');
      if(!type) return {...evidence,'adjustment-save':false};
      type.value='accrual_provision';
      const lines=[{account_name:'Audit fees',debit:'1.25',credit:'0'},{account_name:'Accrued audit fees',debit:'0',credit:'1.24'}];
      fill('adjustment-lines',JSON.stringify(lines));q('save-adjustment').click();await pause();
      evidence['adjustment-validation']=blank&&JSON.stringify(body())===before&&visible(q('adjustment-editor'));
      lines[1].credit='1.25';fill('adjustment-lines',JSON.stringify(lines));q('save-adjustment').click();await pause();
      const after=body();
      evidence['adjustment-save']=JSON.stringify(after)!==before&&q('statement-pane').innerText!==oldPreview&&
        /stale/i.test(document.body.innerText)&&after.trial_balance.lines.every(l=>l.source_doc_id&&l.timestamp)&&
        after.adjustments.at(-1).adjustment_type==='accrual_provision'&&
        new Set(after.adjustments.map(a=>a.adjustment_id)).size===after.adjustments.length;
      return evidence;
    })()""")


def serve(fd, log_path):
    """Wrap the real ASGI app without modifying source; log completed HTTP responses."""
    import uvicorn
    from src.api.main import app

    async def logged(scope, receive, send):
        async def record(message):
            if scope['type'] == 'http' and message['type'] == 'http.response.start':
                with open(log_path, 'a') as stream:
                    stream.write(json.dumps({'method': scope['method'], 'path': scope['path'],
                                             'status': message['status']}) + '\n')
            await send(message)
        await app(scope, receive, record)
    uvicorn.run(logged, fd=fd, log_level='warning', access_log=False)


def run(tb, strict, trace, strict_f15b=False, strict_f15c=False, strict_audit=False, expected_rejection=None):
    chrome_path = shutil.which('google-chrome')
    if not chrome_path:
        raise RuntimeError('Install google-chrome on PATH to run the live legibility sensor.')
    if not tb.is_file() or tb.suffix.lower() not in {'.xlsx', '.xls', '.pdf'}:
        raise ValueError(f'Provide an existing .pdf/.xlsx/.xls Trial Balance with --tb: {tb}')
    with tempfile.TemporaryDirectory(prefix='munshi-chrome-') as profile, socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        port = listener.getsockname()[1]
        env = dict(os.environ, AI_PROVIDER='mock', USD_TO_INR_RATE='85.00')
        server = chrome = cdp = None
        with (OUT / 'server.log').open('w') as server_log, (OUT / 'chrome.log').open('w') as chrome_log:
            try:
                code = 'from checks.check_ui_legibility import serve; import sys; serve(int(sys.argv[1]), sys.argv[2])'
                server = subprocess.Popen([sys.executable, '-c', code, str(listener.fileno()), str(OUT / 'http.jsonl')],
                                          cwd=ROOT, env=env, pass_fds=(listener.fileno(),), stdout=server_log, stderr=server_log)
                listener.close()
                base = f'http://127.0.0.1:{port}'
                deadline = time.monotonic() + 30
                while True:
                    try:
                        with urlopen(base + '/', timeout=1):
                            break
                    except OSError:
                        if server.poll() is not None or time.monotonic() > deadline:
                            raise RuntimeError('App startup failed. Inspect server.log.') from None
                        time.sleep(.1)
                chrome = subprocess.Popen([chrome_path, '--headless=new', '--remote-debugging-port=0',
                                           '--remote-debugging-address=127.0.0.1', f'--user-data-dir={profile}',
                                           '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
                                           '--window-size=1440,1000', 'about:blank'], stdout=chrome_log, stderr=chrome_log)
                active = Path(profile) / 'DevToolsActivePort'
                deadline = time.monotonic() + 20
                while not active.exists():
                    if chrome.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError('Chrome startup failed. Inspect chrome.log and sandbox support.')
                    time.sleep(.1)
                debug_port = active.read_text().splitlines()[0]
                with urlopen(f'http://127.0.0.1:{debug_port}/json/list', timeout=5) as response:
                    target = next(t for t in json.load(response) if t['type'] == 'page')
                cdp = CDP(target['webSocketDebuggerUrl'], trace)
                for domain in ('Page', 'Runtime', 'Network', 'DOM'):
                    cdp.call(domain + '.enable')
                cdp.call('Page.addScriptToEvaluateOnNewDocument', {'source': '''
                  window.__legibilityFrames = new WeakMap();
                  document.addEventListener('load', event => {
                    if(event.target.tagName === 'IFRAME') window.__legibilityFrames.set(event.target, event.target.src);
                  }, true);
                '''})
                cdp.call('Page.navigate', {'url': base + '/'})
                cdp.wait('document.readyState === "complete"')
                cdp.screenshot('01_initial.png')
                trace['initial_dom'] = cdp.js(DOM)
                cdp.wait('!!document.querySelector("input[type=file]")')
                document = cdp.call('DOM.getDocument')['root']['nodeId']
                node = cdp.call('DOM.querySelector', {'nodeId': document, 'selector': 'input[type=file]'})['nodeId']
                cdp.call('DOM.setFileInputFiles', {'nodeId': node, 'files': [str(tb)]})
                # F15 uses an explicit submit/confirmation; F15a must start on file change.
                cdp.js('''(() => { const f=document.querySelector('#fileUploadInput')||document.querySelector('input[type=file]');
                  if(document.querySelector('#fileUploadInput')) {
                    f.dispatchEvent(new Event('change',{bubbles:true})); return;
                  }
                  if(!document.querySelector('[data-testid="drop-zone"]')) {
                    const s=document.querySelector('[name=source_doc_id]'); if(s) s.value=f.files[0].name;
                    f.form.requestSubmit();
                  } })()''')
                if expected_rejection:
                    cdp.wait("""(() => { const s=document.querySelector('#status');
                      const m=document.querySelector('#modalBackdrop');
                      return !!((s&&s.innerText)||'').trim() ||
                        !!document.querySelector('[data-action="inspect-blocked"]') ||
                        !!(m && !m.hidden);
                      })()""")
                    cdp.js("""(() => { const b=document.querySelector('[data-action="inspect-blocked"]');
                      if(b) b.click(); })()""")
                    cdp.wait("""(() => { const s=document.querySelector('#status');
                      const m=document.querySelector('#modalBackdrop');
                      return !!((s&&s.innerText)||'').trim() || !!(m && !m.hidden);
                      })()""")
                    trace['expected_rejection'] = cdp.js("""(() => {
                      const s=document.querySelector('#status');
                      const m=document.querySelector('#modalBackdrop');
                      const a=document.querySelector('#appRoot');
                      return ((s&&s.innerText)||'')+' '+((m&&!m.hidden&&m.innerText)||'')+' '+((a&&a.innerText)||'');
                      })()""")
                    if not re.search(expected_rejection, trace['expected_rejection'], re.I):
                        raise ValueError('Rejection did not match the explicit fixture contract')
                    # Only an observed /ingest 422 with the specified UI reason is expected.
                    errors = trace['http_errors']
                    trace['expected_http_errors'] = [e for e in errors if e.get('status') == 422 and e.get('url', '').endswith('/ingest')]
                    trace['http_errors'] = [e for e in errors if e not in trace['expected_http_errors']]
                    if not trace['expected_http_errors']:
                        raise ValueError('Expected a real /ingest HTTP 422 response')
                    strict = strict_f15b = strict_f15c = strict_audit = False
                elif cdp.js('!!document.querySelector("#appRoot") && !!document.querySelector("#fileUploadInput")'):
                    cdp.wait('''(() => { const a=document.querySelector('#appRoot');
                      return !!a && /Open|Blocked|Integrity Block|PDF Review|Fix & Compile/.test(a.innerText); })()''')
                    strict_f15b = strict_audit = strict_f15c = False
                elif not cdp.js('!!document.querySelector("[data-testid=drop-zone]")'):
                    cdp.wait('!!document.querySelector("#confirm:not(:disabled)")')
                    cdp.js('document.querySelector("#confirm").click(); document.querySelector("#compile").click()')
                    cdp.wait('!!document.querySelector("#preview")?.innerText.trim()')
                else:
                    cdp.wait('''(() => { const e=document.querySelector('[data-testid=pdf-preview]');
                      return e && !!e.getAttribute('src') && window.__legibilityFrames.get(e)===e.src; })()''')
                if strict_f15b:
                    exercise_f15b(cdp, trace)
                if strict_audit:
                    exercise_audit(cdp, trace, tb)
                if strict_f15c:
                    exercise_f15c(cdp, trace)
                # Let response, exception and iframe load events settle while pumping CDP.
                cdp.js('new Promise(resolve => setTimeout(resolve, 750))')
            finally:
                if cdp:
                    try:
                        cdp.screenshot('02_after_upload.png')
                        dom = cdp.js(DOM)
                        preview = dom['hooks'].get('pdf-preview', {})
                        src = preview.get('src', '')
                        if preview.get('frame_loaded') and src.startswith('blob:'):
                            preview['loaded_pdf'] = cdp.js('''(async () => {const e=document.querySelector('[data-testid=pdf-preview]');
                              const r=await fetch(e.src); const b=await r.blob();
                              return e.contentWindow!==null && r.ok && b.type.split(';')[0]==='application/pdf' &&
                                (await b.slice(0,5).text())==='%PDF-';})()''')
                        elif preview.get('frame_loaded') and src:
                            preview['loaded_pdf'] = any(r['url'] == src and r['status'] < 400 and
                                                        r.get('mimeType') == 'application/pdf' for r in trace['http_responses'])
                        trace['dom'] = dom
                        if dom.get('warm_stone'):
                            expected = [e for e in trace['http_errors']
                                        if e.get('status') == 422 and e.get('url', '').endswith('/suggest-mappings')]
                            if expected:
                                trace['expected_http_errors'] = trace.get('expected_http_errors', []) + expected
                                trace['http_errors'] = [e for e in trace['http_errors'] if e not in expected]
                        assess(trace, dom, strict, strict_f15b, strict_f15c, strict_audit)
                    except Exception as exc:
                        trace['evidence_failure'] = str(exc)
                        trace['status'] = 'fail'
                    finally:
                        cdp.sock.close()
                for process in (chrome, server):
                    if process:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tb', type=Path, default=DEFAULT_TB, help='Existing .xlsx fixture (default: tests/fixtures/indian_trial_balance.xlsx)')
    parser.add_argument('--strict-f15a', action='store_true', help='Require visible F15a hooks and loaded PDF; automatic when F15a passes')
    parser.add_argument('--strict-f15b', action='store_true', help='Require F15b attention and interaction behavior; automatic when F15b passes')
    parser.add_argument('--strict-f15b-audit', action='store_true')
    parser.add_argument('--strict-f15c', action='store_true')
    args = parser.parse_args(argv)
    strict = args.strict_f15a or strict_enabled(json.loads((ROOT / 'feature_list.json').read_text()))
    strict_f15b = args.strict_f15b or strict_enabled(json.loads((ROOT / 'feature_list.json').read_text()), '15b')
    catalog = json.loads((ROOT / 'feature_list.json').read_text())
    strict_audit = args.strict_f15b_audit or strict_enabled(catalog, '15b-audit')
    strict_f15c = args.strict_f15c or strict_enabled(catalog, '15c')
    OUT.mkdir(parents=True, exist_ok=True)
    for name in ('01_initial.png', '02_after_upload.png', 'http.jsonl'):
        (OUT / name).unlink(missing_ok=True)
    trace = {'layer': 'ui_legibility', 'status': 'fail', 'strict_f15a': strict, 'strict_f15b': strict_f15b,
             'console_errors': [], 'page_errors': [], 'http_errors': [], 'http_responses': [],
             'dom_checks': [], 'screenshots': []}
    try:
        run(args.tb.resolve(), strict, trace, strict_f15b, strict_f15c, strict_audit)
    except Exception as exc:
        trace['status'] = 'fail'
        trace['failure'] = str(exc)
    if (OUT / 'http.jsonl').exists():
        trace['server_http'] = [json.loads(line) for line in (OUT / 'http.jsonl').read_text().splitlines()]
        expected_ingest = sum(e.get('status') == 422 and e.get('url', '').endswith('/ingest')
                              for e in trace.get('expected_http_errors', []))
        for response in trace['server_http']:
            if response['status'] == 422 and response['path'] == '/ingest' and expected_ingest:
                expected_ingest -= 1
                trace.setdefault('expected_server_http', []).append(response)
                continue
            if response['status'] >= 400:
                trace['http_errors'].append(response)
                trace['status'] = 'fail'
    (OUT / 'trace.json').write_text(json.dumps(trace, indent=2) + '\n')
    print(f'UI legibility: {trace["status"]}; evidence: {OUT / "trace.json"}')
    for check in trace['dom_checks']:
        if check['status'] == 'fail':
            print(f'{check["name"]}: {check["fix"]}')
    for field in ('failure', 'evidence_failure'):
        if field in trace:
            print(trace[field])
    return 0 if trace['status'] == 'pass' else 1


if __name__ == '__main__':
    raise SystemExit(main())
