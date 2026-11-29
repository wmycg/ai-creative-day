export function renderUnrealPlayer(projectId: string): string {
  const id = JSON.stringify(projectId);
  return `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Unreal 云端试玩</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#0b1020;color:#eef3ff;font:16px/1.6 system-ui,sans-serif}main{max-width:760px;margin:10vh auto;padding:32px}h1{font-size:30px}button,a.control{display:inline-block;border:0;border-radius:8px;padding:12px 22px;background:#76a7ff;color:#071225;font-weight:700;cursor:pointer;text-decoration:none}button:disabled{opacity:.5}#status{margin:20px 0;color:#b9c8e8}#player{display:none;position:fixed;inset:0;background:#000}iframe{width:100%;height:100%;border:0}#open{margin-top:12px;display:none}small{color:#8e9bb7}
</style>
</head>
<body>
<main id="launcher"><h1>Unreal 云端试玩</h1><p>每个 GPU 节点同时运行一个独立游戏进程。满员时会在本页排队。</p><button id="start">开始试玩</button><div id="status" role="status"></div><a id="open" class="control" target="_blank" rel="noopener">在新窗口打开</a><p><small>试玩期间请保留本页，以维持会话心跳。</small></p></main>
<div id="player"><iframe id="stream" title="Unreal Pixel Streaming" allow="autoplay; fullscreen; gamepad; clipboard-read; clipboard-write" allowfullscreen></iframe></div>
<script>
const projectId=${id};
let sessionId=null,controlToken=null,heartbeat=null;
const start=document.getElementById('start'),status=document.getElementById('status');
const player=document.getElementById('player'),stream=document.getElementById('stream'),open=document.getElementById('open');
function show(message){status.textContent=message}
async function request(url,options={}){const response=await fetch(url,options);const body=await response.json().catch(()=>({}));if(!response.ok)throw new Error(body.message||'请求失败');return body}
async function poll(){
  if(!sessionId)return;
  try{
    const session=await request('/api/unreal/sessions/'+sessionId,{headers:{'x-session-token':controlToken}});
    if(session.status==='ready'){
      show('会话已就绪');
      stream.src=session.playerUrl;player.style.display='block';
      open.href=session.playerUrl;open.style.display='inline-block';
      heartbeat=setInterval(()=>fetch('/api/unreal/sessions/'+sessionId+'/heartbeat',{method:'POST',headers:{'x-session-token':controlToken}}).catch(()=>{}),10000);
      return;
    }
    if(session.status==='failed'||session.status==='closed'){show(session.error?.message||'会话已结束');start.disabled=false;return}
    show(session.status==='queued'?'排队中：第 '+session.queuePosition+' 位':'正在启动 GPU 游戏进程…');
    setTimeout(poll,2000);
  }catch(error){show(error.message);start.disabled=false}
}
start.addEventListener('click',async()=>{
  start.disabled=true;show('正在申请试玩会话…');
  try{
    const result=await request('/api/unreal/projects/'+projectId+'/sessions',{method:'POST'});
    sessionId=result.session.id;controlToken=result.controlToken;await poll();
  }catch(error){show(error.message);start.disabled=false}
});
window.addEventListener('beforeunload',()=>{if(heartbeat)clearInterval(heartbeat);if(sessionId)fetch('/api/unreal/sessions/'+sessionId,{method:'DELETE',headers:{'x-session-token':controlToken},keepalive:true}).catch(()=>{})});
</script>
</body>
</html>`;
}
