import assert from 'node:assert/strict';
import {createServer} from 'node:http';
import {DatabaseSync} from 'node:sqlite';
import {readFileSync} from 'node:fs';
import {randomUUID} from 'node:crypto';
import {serviceAdmin} from '../src/service-admin.ts';
import {translate} from '../src/translation.ts';
import {speech} from '../src/speech.ts';
import {checkActiveServices} from '../src/service-health.ts';

const owner='owner@example.test';
const issuer='https://qa-team.cloudflareaccess.com';
const audience='qa-service-admin';
const primary='https://primary.example.test/v1/chat/completions';
const directTranslation='https://primary.example.test/v1/translate';
const backup='https://backup.example.test/api/chat/completions';
const voiceRoot='https://audio.example.test/vendor';
const fakeSecrets=['fixture-legacy-chat-key','fixture-legacy-speech-key','fixture-primary-key','fixture-backup-key','fixture-voice-key'];

async function fixture(origin='https://admin.example.test'){
  const sql=new DatabaseSync(':memory:');
  sql.exec('CREATE TABLE rates(key TEXT PRIMARY KEY,n INTEGER,expires_at INTEGER);');
  sql.exec(readFileSync(new URL('../migrations/0009_service_configuration.sql',import.meta.url),'utf8'));
  const DB={prepare(statement){
    const prepared=sql.prepare(statement);
    return {async first(){return prepared.get()??null;},bind(...args){return {
      async first(){return prepared.get(...args)??null;},
      async run(){return prepared.run(...args);},
    };}};
  }};
  const signing=await crypto.subtle.generateKey({name:'RSASSA-PKCS1-v1_5',modulusLength:2048,
    publicExponent:new Uint8Array([1,0,1]),hash:'SHA-256'},true,['sign','verify']);
  const jwk=await crypto.subtle.exportKey('jwk',signing.publicKey);
  const toURL=value=>Buffer.from(value).toString('base64url');
  async function token(overrides={},header={}){
    const now=Math.floor(Date.now()/1000);
    const data=toURL(JSON.stringify({alg:'RS256',kid:'fixture',...header}))+'.'+
      toURL(JSON.stringify({aud:[audience],iss:issuer,sub:'fixed-qa-id',email:owner,exp:now+600,nbf:now-10,...overrides}));
    return data+'.'+toURL(await crypto.subtle.sign('RSASSA-PKCS1-v1_5',signing.privateKey,Buffer.from(data)));
  }
  const env={DB,SERVICE_CONFIG_SECRET:'14'.repeat(32),SERVICE_ADMIN_ORIGIN:origin,SERVICE_ADMIN_ACCESS_ISSUER:issuer,
    SERVICE_ADMIN_ACCESS_AUD:audience,SERVICE_ADMIN_EMAIL:owner,SERVICE_TRANSLATION_ORIGINS:'https://primary.example.test,https://backup.example.test',
    SERVICE_SPEECH_ORIGINS:'https://audio.example.test',DEEPSEEK_API_KEY:fakeSecrets[0],BREEZE_API_KEY:fakeSecrets[1]};
  const calls=[], control={primaryFailure:null,backupFailure:null,speechFailure:false};
  async function upstream(input,options){
    const url=new URL(input);
    if(url.origin===issuer)return Response.json({keys:[{...jwk,kid:'fixture'}]});
    const data=options.body?JSON.parse(options.body):null;
    calls.push({url:url.href,data,headers:options.headers});
    assert.equal(options.redirect,'manual');
    if(url.origin==='https://audio.example.test'){
      assert.equal(options.headers['xi-api-key'],fakeSecrets[4]);
      if(control.speechFailure)return new Response('',{status:401});
      if(url.pathname.endsWith('/voices')){
        return Response.json({voices:[{voice_id:url.searchParams.get('language_code')+'-public',name:'Fixture voice',
          language_code:url.searchParams.get('language_code')}]});
      }
      return Response.json({audio_base64:'//tQAA==',content_type:'audio/mpeg',word_timestamps:[]});
    }
    const failure=url.href===primary||url.href===directTranslation?control.primaryFailure:control.backupFailure;
    if(failure==='network')throw new TypeError('test network failure');
    if(typeof failure==='number')return Response.json({error:{message:'must not echo '+fakeSecrets[2]}},{status:failure});
    if(url.href===directTranslation){
      assert.equal(options.headers.Authorization,'Bearer '+fakeSecrets[2]);
      assert.equal(typeof data.text,'string');
      assert(!('messages' in data));
      if(failure==='filtered')return Response.json({error:'content_filtered'},{status:400});
      return Response.json({translation:failure==='malformed'?'':failure==='merged'?'合并的内容':
        data.text.split('\n\n').map(()=>data.target_language==='zh-TW'?'有效譯文':'有效译文').join('\n\n'),
        metrics:{input_tokens:7,output_tokens:9}});
    }
    let result='有效译文';
    if(data.response_format){
      const form=data.messages[1].content;
      if(form==='Hello.')result=JSON.stringify({translation:'你好'});
      else if(data.messages[0].content.startsWith('Align'))result=JSON.stringify({quote:'世界',certain:true});
      else result=JSON.stringify({units:JSON.parse(form).units.map(row=>({id:row.id,text:'测试'}))});
    }
    return Response.json({choices:[{finish_reason:failure==='filtered'?'content_filter':'stop',
      message:{content:failure==='malformed'?'':result}}]});
  }
  const ownerToken=await token();
  async function admin(path,{body,authorization=ownerToken,from=origin,host=origin}={}){
    const headers={'Cf-Access-Jwt-Assertion':authorization,Origin:from,'Content-Type':'application/json'};
    return serviceAdmin(new Request(host+'/admin'+path,{headers,...(body?{method:'POST',body:JSON.stringify(body)}:{})}),env,upstream);
  }
  const draft={primary:{endpoint:primary,model:'main-model',key:fakeSecrets[2]},
    backup:{endpoint:backup,model:'other-model',key:fakeSecrets[3]},
    speech:{root:voiceRoot,model:'speech-model',key:fakeSecrets[4],voice:'private-zh',language:'zh'}};
  return {sql,env,ownerToken,admin,token,upstream,calls,control,draft};
}

async function runTests(){
  const f=await fixture();
  const {sql,env,admin,token,upstream,calls,control,draft}=f;
  try{
    for(const authorization of ['',await token({email:'another@example.test'}),await token({aud:['bad']}),
      await token({exp:1}),await token({}, {alg:'none'}),f.ownerToken.slice(0,-7)+'invalid123']){
      assert.equal((await admin('/api/config',{authorization})).status,404);
    }
    assert.equal((await admin('',{host:'https://unprotected.example.test'})).status,404);
    assert.equal((await admin('',{})).status,200);
    assert.equal((await admin('/api/test',{body:{revision:0,config:draft},from:'https://external.example.test'})).status,403);
    const initial=await (await admin('/api/config')).json();
    assert.equal(initial.revision,0);
    assert.equal(initial.config.primary.endpoint,'https://api.deepseek.com/chat/completions');
    assert.equal(initial.config.primary.configured,true);
    for(const secret of fakeSecrets)assert(!JSON.stringify(initial).includes(secret));

    const rejected=structuredClone(draft);
    rejected.primary.endpoint='https://169.254.169.254/v1/chat/completions';
    assert.equal((await admin('/api/test',{body:{revision:0,config:rejected}})).status,400);
    assert.equal(calls.length,0);
    control.primaryFailure=401;
    let test=await (await admin('/api/test',{body:{revision:0,config:draft}})).json();
    assert.equal(test.testId,null);
    assert.equal(test.results.primary.state,'failed');
    assert.equal(test.results.backup.state,'ok');
    assert.equal(sql.prepare('SELECT active FROM service_configuration').get().active,null);
    control.primaryFailure=null;
    test=await (await admin('/api/test',{body:{revision:0,config:draft}})).json();
    assert(test.testId);
    const staged=sql.prepare('SELECT staged,active FROM service_configuration').get();
    assert.equal(staged.active,null);
    for(const secret of fakeSecrets)assert(!staged.staged.includes(secret));
    assert.equal((await admin('/api/apply',{body:{revision:0,testId:randomUUID()}})).status,409);
    const appliedResponse=await admin('/api/apply',{body:{revision:0,testId:test.testId,config:rejected}});
    assert.equal(appliedResponse.status,200);
    const applied=await appliedResponse.json();
    assert.equal(applied.revision,1);
    assert.equal(applied.config.primary.endpoint,primary);
    assert.equal(applied.canRollback,true);
    assert.equal((await admin('/api/apply',{body:{revision:0,testId:test.testId}})).status,409);
    for(const secret of fakeSecrets)assert(!JSON.stringify(applied).includes(secret));

    function translation(body){
      return translate(new Request('https://client.example.test/v1/translation',
        {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}),env,upstream);
    }
    for(const failure of [null,401,429,503,'network','malformed','filtered',413]){
      const id=randomUUID();
      control.primaryFailure=failure;
      calls.length=0;
      const response=await translation({text:'Sample message',target:'zh',request_id:id});
      const shouldFallback=failure!==null&&failure!=='filtered'&&failure!==413;
      assert.deepEqual(calls.map(call=>call.url),shouldFallback?[primary,backup]:[primary]);
      assert.equal(response.status,failure==='filtered'||failure===413?502:200);
      assert(!JSON.stringify(await response.json()).includes(fakeSecrets[2]));
      assert.equal((await translation({text:'Sample message',target:'zh',request_id:id})).status,409);
      assert.equal(calls.length,shouldFallback?2:1);
    }
    control.primaryFailure=503;
    control.backupFailure=503;
    assert.equal((await translation({text:'Unavailable',target:'zh',request_id:randomUUID()})).status,502);
    control.backupFailure=null;
    const units={operation:'translate_units',units:[{id:'0',text:'hello',before:'',after:''},
      {id:'1',text:'bye',before:'',after:''}],target:'zh',source:'en',glossary:[],request_id:randomUUID()};
    assert.equal((await (await translation(units)).json()).units.length,2);
    const alignment={operation:'align',source_text:'Hello world',target_text:'你好，世界',selection:'world',
      side:'source',selection_start:6,request_id:randomUUID()};
    assert.equal((await (await translation(alignment)).json()).quote,'世界');
    const polish={operation:'polish',text:'Please wait',original:'Please wait',target:'en',
      instruction:'Use a warm tone',request_id:randomUUID()};
    assert.equal((await translation(polish)).status,200);

    async function say(voiceLanguage){
      return speech(new Request('https://client.example.test/v1/speech/synthesize',{method:'POST',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({text:'Hello.',language:voiceLanguage,request_id:randomUUID()})}),
        env,'test-account',upstream);
    }
    assert.equal((await (await say('zh')).json()).voice_id,'private-zh');
    assert.equal((await (await say('en')).json()).voice_id,'en-public');
    assert(calls.some(call=>call.data?.model_id==='speech-model'));

    const hour=Date.UTC(2026,10,22,9);
    calls.length=0;
    await checkActiveServices(env,hour+900_000,upstream);
    assert.equal(calls.length,0);
    await Promise.all([checkActiveServices(env,hour,upstream),checkActiveServices(env,hour,upstream)]);
    assert.equal(calls.length,4);
    const health=(await (await admin('/api/config')).json()).health;
    assert.equal(health.primary.state,'failed');
    assert.equal(health.backup.state,'ok');
    assert.equal(health.speech.state,'ok');

    const rolled=await (await admin('/api/rollback',{body:{revision:1}})).json();
    assert.equal(rolled.revision,2);
    assert.equal(rolled.config.primary.endpoint,initial.config.primary.endpoint);
    assert.equal(rolled.config.backup,null);
    assert.equal(rolled.health,null);

    const directDraft=structuredClone(draft);
    directDraft.primary.endpoint=directTranslation;
    directDraft.primary.model='';
    control.primaryFailure=null;
    const stagedDirect=await (await admin('/api/test',{body:{revision:2,config:directDraft}})).json();
    assert.equal(stagedDirect.results.primary.state,'ok');
    assert(stagedDirect.testId);
    assert.equal((await admin('/api/apply',{body:{revision:2,testId:stagedDirect.testId}})).status,200);
    calls.length=0;
    const traditional=await (await translation({text:'Sample',target:'zh-Hant',source:'zh',request_id:randomUUID()})).json();
    assert.equal(traditional.translation,'有效譯文');
    assert.deepEqual(traditional.usage,{prompt_tokens:7,completion_tokens:9});
    assert.deepEqual(calls.map(call=>call.url),[directTranslation]);
    assert.deepEqual(calls[0].data,{text:'Sample',target_language:'zh-TW',source_language:'zh-CN'});

    for(const failure of [null,'merged',422,503,'network','malformed','filtered']){
      calls.length=0;
      control.primaryFailure=failure;
      const response=await translation({...units,request_id:randomUUID()});
      const result=await response.json();
      const fellBack=failure!==null&&failure!=='filtered';
      assert.deepEqual(calls.map(call=>call.url),fellBack?[directTranslation,backup]:[directTranslation]);
      assert.deepEqual(calls[0].data,{text:'hello\n\nbye',target_language:'zh-CN',source_language:'en'});
      assert.equal(response.status,failure==='filtered'?502:200);
      if(failure!=='filtered')assert.deepEqual(result.units.map(unit=>unit.id),['0','1']);
    }
    control.primaryFailure=null;
    calls.length=0;
    assert.equal((await translation({...polish,request_id:randomUUID()})).status,200);
    assert.equal((await translation({...alignment,request_id:randomUUID()})).status,200);
    assert.deepEqual(calls.map(call=>call.url),[backup,backup]);

    calls.length=0;
    const defaults={...env,SERVICE_CONFIG_SECRET:undefined,
      TRANSLATION_PRIMARY_ENDPOINT:directTranslation,TRANSLATION_PRIMARY_API_KEY:fakeSecrets[2]};
    const defaultResponse=await translate(new Request('https://client.example.test/v1/translation',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({text:'Hello.',target:'zh',request_id:randomUUID()})}),
      defaults,upstream);
    assert.equal(defaultResponse.status,200);
    assert.deepEqual(calls.map(call=>call.url),[directTranslation]);

    console.log('Service admin: signed owner-only access, origin checks, encrypted staging, atomic apply and rollback, speech defaults, chat failover, and scheduled probes passed.');
  }finally{sql.close();}
}

async function serve(){
  let f;
  const server=createServer(async(req,res)=>{
    const chunks=[];
    for await(const part of req)chunks.push(part);
    const headers=new Headers(req.headers);
    headers.set('Cf-Access-Jwt-Assertion',f.ownerToken);
    const body=Buffer.concat(chunks);
    const response=await serviceAdmin(new Request(f.env.SERVICE_ADMIN_ORIGIN+req.url,{method:req.method,headers,
      ...(body.length?{body}:{})}),f.env,f.upstream);
    res.writeHead(response.status,Object.fromEntries(response.headers));
    res.end(Buffer.from(await response.arrayBuffer()));
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const origin='http://127.0.0.1:'+server.address().port;
  f=await fixture(origin);
  console.log(origin);
  process.stdin.resume();
  process.stdin.once('end',()=>server.close(()=>f.sql.close()));
}

if(process.argv.includes('--serve'))await serve();
else await runTests();
