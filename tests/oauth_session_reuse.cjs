const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const script=fs.readFileSync(process.argv[2],'utf8');
async function run({saved=null,origin='https://www.routergrowth.com',valid=true,kind='session',hash=''}={}){
 const elements={}; const calls=[]; const writes=[]; const redirects=[];
 const el=id=>elements[id]??=( {textContent:'',classList:{toggle(c,on){this.hidden=on}},addEventListener(){},focus(){}} );
 el('cfgdata').textContent=JSON.stringify({client_id:'test',state:'state'});
 el('origins').textContent=JSON.stringify({api:'https://api.routergrowth.com',web:'https://www.routergrowth.com'});
 el('appname').textContent=JSON.stringify('FindUGC'); el('firstparty').textContent='false';
 const context=vm.createContext({document:{getElementById:el},location:{origin,pathname:'/oauth/authorize',search:'?client_id=test&state=state',hash,replace:u=>redirects.push(u)},localStorage:{getItem:()=>saved,setItem:(k,v)=>writes.push([k,v])},sessionStorage:{getItem:()=>null},history:{replaceState(){}},URL,URLSearchParams,AbortSignal,fetch:async(url,options)=>{calls.push([url,options]);return {ok:valid,json:async()=>url.endsWith('/providers')?{providers:[]}:{auth_kind:kind,session:{},organization:{name:'Test workspace'}}}}});
 vm.runInContext(script,context); await new Promise(r=>setTimeout(r,10));
 return {elements,calls,writes,redirects,context};
}
test('valid dashboard session opens consent and never approves automatically',async()=>{const r=await run({saved:'rg_sess_test'}); assert.equal(r.elements.consent.classList.hidden,false);assert.equal(r.elements.orgname.textContent,'Test workspace');assert.equal(r.calls.filter(([u])=>u.endsWith('/oauth/consent')).length,0);assert.equal(r.redirects.length,0);});
test('expired session falls back to login',async()=>{const r=await run({saved:'rg_sess_expired',valid:false});assert.equal(r.elements.signin.classList.hidden,false);assert.equal(r.writes.length,0);});
test('API keys cannot substitute for a dashboard session',async()=>{const r=await run({saved:'rg_live_fake'});assert.equal(r.calls.filter(([u])=>u.endsWith('/whoami')).length,0);assert.equal(r.elements.signin.classList.hidden,false);});
test('server must identify a session, not just accept a token',async()=>{const r=await run({saved:'rg_sess_fake',kind:'api_key'});assert.equal(r.elements.signin.classList.hidden,false);assert.equal(r.writes.length,0);});
test('API origin moves to dashboard origin preserving OAuth state and no credentials',async()=>{const r=await run({origin:'https://api.routergrowth.com'});assert.deepEqual(r.redirects,['https://www.routergrowth.com/oauth/authorize?client_id=test&state=state']);});
test('switch account shows login without silently consenting',async()=>{const r=await run({saved:'rg_sess_test'});r.elements['switch-account'].onclick();assert.equal(r.elements.consent.classList.hidden,true);assert.equal(r.elements.signin.classList.hidden,false);assert.equal(vm.runInContext('session',r.context),null);});
