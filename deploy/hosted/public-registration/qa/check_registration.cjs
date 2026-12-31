// Run with Node from the hosted source root. Unit-test callback and middleware decisions
// with fake provider events and a local stub. No real Google accounts or secrets are used.
const assert = require('node:assert/strict');
const { createRequire } = require('node:module');
const fs = require('node:fs');
const path = require('node:path');
const fromWeb = createRequire(path.resolve('web/package.json'));
const ts = fromWeb('typescript');
function load(name, imports = {}) {
  const compiled = ts.transpileModule(fs.readFileSync('web/' + name, 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, esModuleInterop: true },
  });
  const out = {};
  new Function('require', 'exports', compiled.outputText)(k => {
    if (!(k in imports)) throw Error('Unexpected import ' + k);
    return imports[k];
  },out);
  return out;
}

async function run() {
  Object.assign(process.env, { FREE_BETA:'1', BETA_EMAILS:'invited@example.org', PUBLIC_REGISTRATION:'1',
    DESKTOP_MODE:'0', INTERNAL_API_TOKEN:'fixture', INTERNAL_API_BASE:'https://example.invalid',
    AUTH_GOOGLE_ID:'test', AUTH_GOOGLE_SECRET:'test' });
  let cb;
  const reg = load('lib/registration.ts');
  const auth = load('auth.ts', {
    '@/lib/registration': reg,
    'next-auth/providers/google': () => ({}),
    'next-auth': options => { cb = options.callbacks; return { auth: fn => fn }; },
  });
  const guard = load('middleware.ts', {
    '@/auth': auth, 'next/server': fromWeb('next/server'),
  }).default;
  const data = email => ({account:{provider:'google',providerAccountId:'account'},
    user:{email},profile:{sub:'account',email,email_verified:true}});
  let requests=0;
  global.fetch=async (url,opts) => {
    requests++;
    assert.equal(url,'https://example.invalid/api/auth/upsert-user');
    const body=JSON.parse(opts.body);
    assert.equal(body.email_verified,true);
    assert.equal(opts.headers['X-Internal-Token'],'fixture');
    return Response.json({id:'fixture-id',registration_only:body.email!=='invited@example.org'});
  };
  const invalid=data('pending@example.org');
  invalid.profile.email_verified=false;
  assert.equal(await cb.signIn(invalid),'/login?error=VerificationRequired');
  const pending=data('pending@example.org');
  process.env.PUBLIC_REGISTRATION='0';
  assert.equal(await cb.signIn(pending),'/login?error=InviteRequired');
  assert.equal(requests,0);
  process.env.PUBLIC_REGISTRATION='1';
  const sessionFor=async event=>{
    assert.equal(await cb.signIn(event),true);
    const token=await cb.jwt({token:{email:event.user.email},user:event.user});
    assert(token);
    return [token,await cb.session({token,session:{user:{email:event.user.email}}})];
  };
  const [token,session]=await sessionFor(pending);
  assert.equal(session.user.registrationOnly,true);
  assert(!session.user.betaVerified && !session.user.id);
  function check(session,route) {
    const url='https://example.invalid'+route;
    return guard({url,auth:session,nextUrl:new URL(url),headers:new Headers()});
  }
  for (const route of ['/generate','/upload','/wallet','/new','/library','/dashboard','/admin']) {
    const response=check(session,route);
    assert.equal(response.status,307);
    assert.equal(new URL(response.headers.get('location')).pathname,'/login');
  }
  for (const route of ['/api/me','/api/generate','/api/pro/order','/api/wallet/order']) {
    assert.equal(check(session,route).status,401);
  }
  assert.equal(check(session,'/login'),undefined);
  assert.equal(check(session,'/api/auth/upsert-user').status,404);
  const [,invited]=await sessionFor(data('invited@example.org'));
  assert.equal(invited.user.betaVerified,true);
  assert.equal(check(invited,'/generate'),undefined);
  assert.equal(check(invited,'/api/me').status,200);
  process.env.BETA_EMAILS='pending@example.org';
  assert.equal((await cb.jwt({token})).betaVerified,false);
  process.env.PUBLIC_REGISTRATION='0';
  assert.equal(await cb.jwt({token}),null);
  console.log('PASS verified Google events, registration hold switch, pending sessions, all app gates and invited access');
}
run().catch(e=>{ console.error(e); process.exitCode=1; });
