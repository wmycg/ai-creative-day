export function renderAdminPage(): string {
  return `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>网页试玩平台 · 管理后台</title>
<style>
:root{color-scheme:dark;font:15px/1.55 system-ui,sans-serif}*{box-sizing:border-box}body{margin:0;background:#0b1020;color:#e9efff}header{padding:24px 5vw;background:#111a30;border-bottom:1px solid #263453}main{max-width:1100px;margin:30px auto;padding:0 24px}section{background:#131d33;border:1px solid #283858;border-radius:12px;padding:22px;margin-bottom:22px}label{display:block;margin:12px 0 5px;color:#aebbd6}input,select,button{font:inherit;border-radius:7px;border:1px solid #3a4c70;padding:10px;background:#0d1629;color:#fff}input,select{width:100%}button{background:#77a7ff;color:#081326;border:0;font-weight:700;cursor:pointer;margin-top:16px}button:disabled{opacity:.5}.project{border-top:1px solid #2b3b5b;padding:18px 0}.project h3{margin:0 0 6px}.muted{color:#9dabc7}.badge{display:inline-block;padding:2px 8px;border-radius:99px;background:#243555;margin-right:8px}.failed{color:#ff9c9c}.succeeded{color:#8ee6b0}a{color:#9dbdff}pre{white-space:pre-wrap;max-height:420px;overflow:auto;background:#080d18;padding:16px;border-radius:8px}#status{min-height:24px;color:#b9c8e8}.row{display:grid;grid-template-columns:1fr 1fr;gap:16px}@media(max-width:700px){.row{grid-template-columns:1fr}}
</style>
</head>
<body><header><h1>网页试玩平台</h1><span class="muted">Unity Web · Godot Web · Unreal Pixel Streaming 2</span></header>
<main>
<section><h2>上传游戏 ZIP</h2>
<p class="muted">Godot 上传本地导出的 Web 游戏包；Unity / Unreal 上传原工程。</p>
<label>管理员密钥</label><input id="token" type="password" autocomplete="off" placeholder="ADMIN_TOKEN">
<label>ZIP 文件</label><input id="file" type="file" accept=".zip,application/zip">
<div class="row"><div><label>已有工程 ID（留空则创建工程）</label><input id="projectId" placeholder="填写后上传新版本"></div><div><label>已有工程引擎</label><select id="engine"><option value="godot">Godot</option><option value="unity">Unity</option><option value="unreal">Unreal</option></select></div></div>
<button id="upload">上传并处理</button><div id="status" role="status"></div></section>
<section><h2>工程与构建</h2><button id="refresh">刷新</button><div id="projects"></div></section>
<section><h2>构建日志</h2><pre id="log">选择下方构建任务查看日志。</pre></section>
</main>
<script>
const tokenInput=document.getElementById('token'),fileInput=document.getElementById('file'),projects=document.getElementById('projects');
const statusBox=document.getElementById('status'),logBox=document.getElementById('log');
tokenInput.value=sessionStorage.getItem('adminToken')||'';
tokenInput.addEventListener('change',()=>{sessionStorage.setItem('adminToken',tokenInput.value);load()});
function token(){if(!tokenInput.value)throw new Error('请先填写管理员密钥');return tokenInput.value}
function esc(value){return String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function api(path,options={}){options.headers={...(options.headers||{}),Authorization:'Bearer '+token()};const response=await fetch(path,options);const body=await response.json().catch(()=>({}));if(!response.ok)throw new Error(body.message||'请求失败');return body}
async function load(){
  try{const data=await api('/admin/api/projects');projects.innerHTML='';
    for(const project of data.projects){
      const detail=await api('/admin/api/projects/'+project.engine+'/'+project.id);
      const builds=detail.builds.map(build=>'<div><span class="badge">'+esc(build.engine)+'</span><strong class="'+esc(build.status)+'">'+esc(build.status)+'</strong> · '+esc(build.stage)+' · '+esc(build.engineVersion)+' <button data-log="'+esc(build.engine)+'/'+esc(build.id)+'">日志</button>'+(build.error?'<div class="failed">'+esc(build.error.code)+'：'+esc(build.error.message)+'</div>':'')+'</div>').join('');
      const card=document.createElement('div');card.className='project';card.innerHTML='<h3>'+esc(project.name)+'</h3><div class="muted">'+esc(project.id)+' · <a href="'+esc(project.playUrl)+'" target="_blank" rel="noopener">固定试玩链接</a></div>'+builds;projects.appendChild(card);
    }
    projects.querySelectorAll('[data-log]').forEach(button=>button.addEventListener('click',()=>showLog(button.dataset.log)));
    if(data.projects.length===0)projects.innerHTML='<p class="muted">尚无工程。</p>';
  }catch(error){projects.innerHTML='<p class="failed">'+esc(error.message)+'</p>'}
}
async function showLog(path){try{const response=await fetch('/admin/api/builds/'+path,{headers:{Authorization:'Bearer '+token()}});logBox.textContent=await response.text()}catch(error){logBox.textContent=error.message}}
document.getElementById('refresh').addEventListener('click',load);
document.getElementById('upload').addEventListener('click',async()=>{
  const button=document.getElementById('upload');
  try{if(!fileInput.files[0])throw new Error('请选择原工程 ZIP');const form=new FormData();form.append('file',fileInput.files[0]);const id=document.getElementById('projectId').value.trim();const engine=document.getElementById('engine').value;button.disabled=true;statusBox.textContent='正在上传…';const result=await api(id?'/admin/api/projects/'+engine+'/'+id+'/builds':'/admin/api/projects',{method:'POST',body:form});statusBox.textContent='已提交 '+result.build.engine+' 构建：'+result.build.id;fileInput.value='';await load()}catch(error){statusBox.textContent=error.message}finally{button.disabled=false}
});
setInterval(()=>{if(tokenInput.value)load().catch(()=>{})},5000);
</script></body></html>`;
}
