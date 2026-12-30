// page.mjs CHROME PROFILE URL OLD [FILE NEW]: opens the page in a real browser and waits for the text OLD.
// With FILE: replaces OLD by NEW in that file and waits until the open page shows NEW. Prints one line of JSON.
import {spawn} from 'node:child_process'; import {readFileSync,writeFileSync} from 'node:fs'
const [chrome,profile,url,old,file,neu]=process.argv.slice(2), sleep=ms=>new Promise(r=>setTimeout(r,ms)), out={errors:[]}
const args=['--headless','--remote-debugging-port=0','--user-data-dir='+profile,'--no-first-run','--no-default-browser-check','--use-mock-keychain','--password-store=basic','--disable-background-networking',...(process.env.ACCEPT_CHROME_ARGS||'').split(' ').filter(Boolean),'about:blank']
const c=spawn(chrome,args,{stdio:['ignore','ignore','pipe']}); let code=1
try{
  const port=await new Promise((ok,no)=>{let b='';c.stderr.on('data',d=>{b+=d;const m=b.match(/127\.0\.0\.1:(\d+)\/devtools/);if(m)ok(m[1])});c.on('exit',()=>no(Error('the browser ended: '+b.slice(-400))));setTimeout(()=>no(Error('the browser did not start')),20000)})
  const t=(await (await fetch(`http://127.0.0.1:${port}/json`)).json()).find(t=>t.type==='page')
  const w=new WebSocket(t.webSocketDebuggerUrl); await new Promise(r=>w.onopen=r); let n=0; const wait={}
  const gone=new Promise((_,no)=>{w.onclose=()=>sleep(200).then(()=>no(Error('the browser ended while it showed the page: '+c.exitCode+' '+c.signalCode)))}); gone.catch(()=>{})
  w.onmessage=e=>{const m=JSON.parse(e.data); if(m.id)wait[m.id]?.(m.result)
    if(m.method==='Runtime.exceptionThrown')out.errors.push(m.params.exceptionDetails.exception?.description?.split('\n')[0]??m.params.exceptionDetails.text)
    if(m.method==='Runtime.consoleAPICalled'&&m.params.type==='error')out.errors.push(m.params.args.map(a=>a.value??a.description).join(' ').slice(0,300))
    if(m.method==='Log.entryAdded'&&m.params.entry.level==='error')out.errors.push(m.params.entry.text+' '+(m.params.entry.url??''))}
  const call=(method,params={})=>Promise.race([gone,new Promise(r=>{wait[++n]=r;w.send(JSON.stringify({id:n,method,params}))})])
  const js=async e=>(await call('Runtime.evaluate',{expression:e,returnByValue:true}))?.result?.value
  const shows=async(text,s)=>{const b=Date.now();while(Date.now()-b<s*1000){if(String(await js('document.body?.innerText')).includes(text))return Date.now()-b;await sleep(100)}return null}
  await call('Runtime.enable');await call('Log.enable');await call('Page.enable'); await call('Page.navigate',{url})
  out.opened_ms=await shows(old,40)
  if(out.opened_ms!==null&&file){
    await sleep(2000); await js('window.__same=1'); const s=readFileSync(file,'utf8'); if(!s.includes(old))throw Error(old+' is not in '+file); writeFileSync(file,s.replace(old,neu))
    out.changed_ms=await shows(neu,20); out.without_reload=(await js('window.__same'))===1 }
  if(out.opened_ms===null||(file&&out.changed_ms===null))out.text=String(await js('document.body?.innerText')).slice(0,400); code=0
}catch(e){out.error=e.message}
console.log(JSON.stringify(out)); c.removeAllListeners('exit'); c.kill(); await Promise.race([new Promise(r=>c.on('exit',r)),sleep(5000)]); process.exit(code)
