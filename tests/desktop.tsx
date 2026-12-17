import {act, useRef} from 'react'
import {createRoot} from 'react-dom/client'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {$subagentsBySession} from '@/store/subagents'
import {useMessageStream} from '@/app/session/hooks/use-message-stream'
import {toChatMessages} from '@/lib/chat-messages'
import {coalesceToolOnlyAssistants, createToolMergeCache, toRuntimeMessage, createClientSessionState} from '@/lib/chat-runtime'
import {deriveChangedFiles} from '@/components/assistant-ui/thread/changed-files'
import {ChangedFilesCard} from '@/components/assistant-ui/thread/changed-files-card'

const frames = JSON.parse(readFileSync(process.argv[2], 'utf8'))
const EMPTY_PARTS = []
let view
const useAuiState = select => select(view)
/* SELECTOR */

function stream(events) {
  const session = events[0].session_id
  const states = new Map()
  let dispatch, hydrations = 0
  function Harness(){
    dispatch = useMessageStream({
      activeSessionIdRef:useRef(session), sessionStateByRuntimeIdRef:useRef(states),
      refreshSessions:async()=>{}, refreshHermesConfig:async()=>{}, hydrateFromStoredSession:async()=>{hydrations++},
      queryClient: {invalidateQueries:async()=>{},getQueryData:()=>null},
      updateSessionState:(id, update) => {
        const next = update(states.get(id) ?? createClientSessionState())
        states.set(id,next)
        return next
      }
    }).handleGatewayEvent
    return null
  }
  const root = createRoot(document.createElement('div'))
  act(()=>root.render(<Harness/>))
  for(const event of events){
    act(()=>dispatch(event))
  }
  act(()=>root.unmount())
  const state = states.get(session)
  assert.equal(state.busy,false)
  assert.equal(hydrations,0)
  return convert(state.messages)
}

function convert(messages) {
  return coalesceToolOnlyAssistants(messages,createToolMergeCache()).map(toRuntimeMessage)
}

const container = document.getElementById('root')
const card = createRoot(container)
function render(message, isLast) {
  view = { message: {...message, parts: message.content}, thread: {messages:[isLast ? message : {id:"later"}]} }
  act(()=>card.render(<SettledChangedFiles/>))
  return container.querySelector('[data-slot=aui_changed-files]')
}
for (const [name, rows] of [
  ['fast',[['quick.py',2,1]]], ['backlog',[['post_turn.py',1,0]]], ['multi',[['quick.py',3,2]]],
  ['grove',[['grove.py',4,0],['test_grove.py',15,0]]]
]) {
  const messages = stream(frames[name])
  const last = messages.at(-1)
  assert.equal(last.status.type,'complete')
  assert.equal(last.content.at(-1).type,'text')
  const edits = frames[name].filter(f=>f.type==='tool.complete' && f.payload.inline_diff)
  const files = rows.map(([file, added, removed], i) => {
    const path = edits[i].payload.args.path
    assert.ok(path.endsWith('/'+file))
    return {path, name:file, added, removed}
  })
  assert.deepEqual(deriveChangedFiles(last.content),files)
  if(name==='grove') {
    const {session_id, payload} = frames.grove.find(f=>f.type==='subagent.start')
    const row = $subagentsBySession.get()[session_id].find(r=>r.id===payload.subagent_id)
    assert.equal(row.toolCount,4)
    assert.deepEqual(row.filesWritten,['grove.py','test_grove.py'])
    const text = row.stream.filter(e=>e.kind==='progress').map(e=>e.text).join(' ')
    assert.ok(text.includes('Edit requests: grove.py') && text.includes('test_grove.py +15 -0'))
    assert.ok(text.includes('unittest: exit 0 · Ran 3 tests · OK'))
    assert.ok(!/Other|hidden|sleep|cat >/.test(text))
    console.log('grove activity: both files and unittest outcome in Desktop roster')
  }
  if(name==='multi' || name==='grove') {
    assert.equal(messages.length,2)
    assert.ok(messages[0].content.some(p=>p.type==='text' && p.text.includes('**Status:** Checking the fix.')))
    assert.equal(deriveChangedFiles(messages[0].content).length,0)
  }
  assert.equal(render(last,false),null)
  assert.equal(render({...last,status:{type:'running'}},true),null)
  const dom = render(last,true)
  assert.ok(dom.textContent.includes(files.length === 1 ? '1 file changed' : '2 files changed'))
  const buttons = dom.querySelectorAll('button')
  assert.equal(buttons[0].textContent,'Review')
  for (const [i, file] of files.entries()) {
    const button = buttons[i+1]
    assert.ok(button.textContent.startsWith(file.name))
    assert.equal(button.querySelector('[class*="--ui-green"]').textContent, '+'+file.added)
    if(file.removed)assert.equal(button.querySelector('[class*="--ui-red"]').textContent,'−'+file.removed)
  }
  global.clicks=[]
  act(()=>buttons.forEach(button=>button.click()))
  assert.deepEqual(global.clicks,['Review',...files.map(file=>file.path)])
  console.log(name,'settled:',dom.textContent,'· all click handlers OK')
}
const reload = convert(toChatMessages(frames.history.messages))
assert.equal(reload.at(-1).status.type,'complete')
assert.equal(render(reload.at(-1),true),null)
assert.ok(reload.some(m=>m.content.some(p=>p.toolName==='tool_call' && p.args?.name==='freehand_run')))
const report = reload.at(-1).content.filter(p=>p.type==='text').map(p=>p.text).join(' ')
assert.ok(report.includes('`grove.py` +4/-0') && report.includes('`test_grove.py` +15/-0'))
assert.ok(report.includes('unittest: exit 0 · Ran 3 tests · OK'))
console.log('history hydration: Markdown files and check retained, viewer-only observation absent')
act(()=>card.unmount())
