// Read-only integration against the installed Desktop sources and existing pnpm cache.
const path = require('node:path')
const fs = require('node:fs')
const hermes = process.env.HERMES_SRC || path.join(require('node:os').homedir(), '.hermes/hermes-agent')
const src = path.join(hermes, 'apps/desktop/src')
const deps = path.join(hermes, 'node_modules/.pnpm/node_modules')
const dep = name => require(path.join(deps, name))
const dom = new (dep('jsdom').JSDOM)('<!DOCTYPE html><div id="root"></div>', {pretendToBeVisual:true,url:'http://localhost'})
global.window = dom.window
global.document = dom.window.document
global.IS_REACT_ACT_ENVIRONMENT = true
const assistant = fs.readFileSync(path.join(src, 'components/assistant-ui/thread/assistant-message.tsx'), 'utf8')
const selector = assistant.match(/const SettledChangedFiles: FC = [\s\S]*?\n}/)[0]

// Stub application stores, unavailable packages & decoration, NOT the event
// reducer, message stream hook, message parts, selector, card or diff parser.
const scaffold = `
const pass = props => props.children
const noop = () => undefined
const atom = {get: () => undefined, subscribe: () => noop, listen: () => noop}
return new Proxy({
  __esModule:true, QueryClient:class {setQueryDefaults(){}}, isRecord: x=>!!x && typeof x==='object' && !Array.isArray(x),
  useI18n: () => ({ t: { assistant: { thread: {
    filesChanged: n => n + (n === 1 ? ' file changed' : ' files changed'), reviewChanges: 'Review'
  }}}}),
  useSessionView: () => ({kind:'primary'}), useComposerScope: () => ({target:'main'}),
  $hapticsMuted:{get:()=>true}, $voicePlayback:{...atom,get:()=>({status:"idle"})}, useStore: noop, replayPendingApproval:async()=>{}, FadeScroll: pass, Tip: pass, FileTypeIcon: () => null,
  motion: {span: 'span'}, useSpring: value => ({value, set:noop}), useTransform:(v,f) => f(v.value),
  openReviewForPath: path => global.clicks.push(path), revealReview: () => global.clicks.push('Review'),
  cn: (...args) => args.join(' '), $sessionStates:{...atom,get:()=>({})}, $activeGatewayProfile:{...atom,get:()=> 'default'},
  normalizeProfileKey: name => name || 'default', $connection:{...atom,get:()=>({})},
}, {get: (obj,k) => obj[k] || (String(k).startsWith('$') ? atom : noop)})
`

async function main() {
  const build = await dep('esbuild').build({
    stdin: {contents: fs.readFileSync(path.join(__dirname,'desktop.tsx'), 'utf8').replace('/* SELECTOR */',selector),
            resolveDir:src, loader:'tsx'},
    define:{"import.meta.hot":"false"},nodePaths: [deps], platform:'node', bundle:true, write:false, format:'cjs', jsx:'automatic',
    alias: {'@': src, '@hermes/shared': path.join(hermes,'apps/shared/src')},
    plugins:[{name:'headless', setup(build){
      build.onResolve({filter:/^@\/store\/subagents$/}, () => ({path:path.join(src,'store/subagents.ts')}))
      build.onResolve({filter:/^(?:@icons-pack|.*\.css$|.*\/tour\/|@assistant-ui\/core|@tanstack|driver\.js|@\/lib\/(?:icons|brand-icon|pixel-icon-registry)|@\/components\/pane-shell|@\/store\/|@\/i18n|@\/components\/(?:onboarding\/|assistant-ui\/directive-text|ui\/(?:fade-scroll|file-type-icon|tooltip)|chat\/widget-shell)|@\/app\/chat\/|@\/lib\/utils$|@nanostores\/|motion\/|.*\/use-prompt-actions\/stop-turn)/}, () => ({path:'chrome', external:true}))
    }}]
  })
  const stubs = new Function(scaffold)()
  new Function('require', 'module', build.outputFiles[0].text)(name => name === 'chrome' ? stubs : require(name), module)
}
main().catch(error => {console.error(error.stack);process.exitCode=1})
