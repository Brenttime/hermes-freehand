import {act, useRef} from 'react'
import {createRoot} from 'react-dom/client'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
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
for (const [name, file, added, removed] of [
  ['fast','quick.py',2,1], ['backlog','post_turn.py',1,0], ['multi','quick.py',3,2]
]) {
  const messages = stream(frames[name])
  const last = messages.at(-1)
  assert.equal(last.status.type,'complete')
  assert.equal(last.content.at(-1).type,'text')
  const edits = frames[name].filter(f=>f.type==='tool.complete' && f.payload.inline_diff)
  const path = edits[0].payload.args.path
  assert.ok(path.endsWith('/'+file))
  assert.deepEqual(deriveChangedFiles(last.content),[{path, name:file, added, removed}])
  if(name==='multi') {
    assert.equal(messages.length,2)
    assert.ok(messages[0].content.some(p=>p.type==='text' && p.text.includes('**Status:** Checking the fix.')))
    assert.equal(deriveChangedFiles(messages[0].content).length,0)
  }
  assert.equal(render(last,false),null)
  assert.equal(render({...last,status:{type:'running'}},true),null)
  const dom = render(last,true)
  assert.ok(dom.textContent.includes('1 file changed'))
  const buttons = dom.querySelectorAll('button')
  assert.equal(buttons[0].textContent,'Review')
  assert.ok(buttons[1].textContent.startsWith(file))
  assert.equal(dom.querySelector('[class*="--ui-green"]').textContent, '+'+added)
  if(removed)assert.equal(dom.querySelector('[class*="--ui-red"]').textContent,'−'+removed)
  global.clicks=[]
  act(()=>{buttons[0].click();buttons[1].click()})
  assert.deepEqual(global.clicks,['Review',path])
  console.log(name,'settled:',dom.textContent,'· both click handlers OK')
}
const reload = convert(toChatMessages(frames.history.messages))
assert.equal(reload.at(-1).status.type,'complete')
assert.equal(render(reload.at(-1),true),null)
assert.ok(reload.some(m=>m.content.some(p=>p.toolName==='tool_call' && p.args?.name==='freehand_run')))
console.log('history hydration: real tool retained, viewer-only observation absent')
act(()=>card.unmount())
