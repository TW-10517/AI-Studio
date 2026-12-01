"""Deterministic app templates. Each generator returns a dict of
{relative_path: file_contents}. Used by the developer agents as a guaranteed
baseline — the LLM output refines metadata and plans around them.

Keeping tiny generated apps deterministic means the end-to-end flow is
robust on CPU-only hardware with small helper models, while the office
animation still shows real LLM activity for the analytic phases.
"""
from __future__ import annotations

from typing import Callable


_INDEX_SHELL = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{title}</title>
<style>
:root{{color-scheme:dark;--bg:#0a0d19;--card:#111628;--line:rgba(255,255,255,.08);
  --text:#e5e7eb;--muted:#94a3b8;--accent:#6366f1;--accent-2:#818cf8;--ok:#10b981;--rose:#f43f5e}}
*{{box-sizing:border-box}}
body{{margin:0;font-family:Inter,system-ui,sans-serif;background:
  radial-gradient(900px 400px at 20% -10%,rgba(99,102,241,.14),transparent 60%),var(--bg);
  color:var(--text);min-height:100vh;padding:40px 16px;display:flex;justify-content:center}}
.app{{width:100%;max-width:560px}}
h1{{font-size:24px;margin:0 0 4px;letter-spacing:-.01em}}
.sub{{color:var(--muted);font-size:13px;margin-bottom:24px}}
.card{{background:linear-gradient(180deg,rgba(20,26,43,.9),rgba(16,20,34,.8));
  border:1px solid var(--line);border-radius:14px;padding:16px;
  box-shadow:0 20px 40px -20px rgba(0,0,0,.6)}}
{style}
</style>
</head>
<body>
<div class="app">
  <h1>{title}</h1>
  <div class="sub">{sub}</div>
  <div class="card">{body}</div>
  <div style="color:var(--muted);font-size:11px;margin-top:16px;text-align:center">
    built by AI Studio · local models · {app_id}
  </div>
</div>
<script>{script}</script>
</body>
</html>
"""


def _todo() -> dict[str, str]:
    body = """
    <form id="f" style="display:flex;gap:8px;margin-bottom:12px">
      <input id="t" required placeholder="What needs doing?" autocomplete="off"
             style="flex:1;background:rgba(10,13,25,.8);border:1px solid var(--line);
             border-radius:10px;padding:9px 12px;color:var(--text);font-size:14px;outline:none"/>
      <button style="padding:9px 14px;border:0;border-radius:10px;background:var(--accent);color:#fff;
        font-weight:500;cursor:pointer;font-size:13px">Add</button>
    </form>
    <ul id="l" style="list-style:none;padding:0;margin:0;display:flex;flex-direction:column;gap:6px"></ul>
    <div id="empty" style="color:var(--muted);font-size:12px;text-align:center;padding:20px 0">No tasks yet.</div>
    """
    style = """
    li{display:flex;align-items:center;gap:10px;padding:10px 12px;border:1px solid var(--line);
       border-radius:10px;background:rgba(10,13,25,.7);transition:all .2s}
    li:hover{border-color:rgba(99,102,241,.3)}
    li.done{opacity:.55}
    li.done .txt{text-decoration:line-through;color:var(--muted)}
    li input[type=checkbox]{accent-color:var(--accent);width:16px;height:16px}
    li .txt{flex:1;font-size:14px}
    li button{background:transparent;color:var(--muted);border:0;cursor:pointer;font-size:13px;padding:4px 6px}
    li button:hover{color:var(--rose)}
    """
    script = """
    const K='aistudio.todo.v1';
    const load=()=>{try{return JSON.parse(localStorage.getItem(K))||[]}catch{return[]}};
    const save=x=>localStorage.setItem(K,JSON.stringify(x));
    const $=s=>document.querySelector(s);
    function render(){
      const items=load(); const l=$('#l'); l.innerHTML='';
      $('#empty').style.display = items.length?'none':'block';
      items.forEach((t,i)=>{
        const li=document.createElement('li'); if(t.done) li.classList.add('done');
        li.innerHTML=`<input type="checkbox" ${t.done?'checked':''}/>
          <span class="txt">${escapeHtml(t.text)}</span><button title="remove">×</button>`;
        li.querySelector('input').onchange=()=>{t.done=!t.done;save(items);render()};
        li.querySelector('button').onclick=()=>{items.splice(i,1);save(items);render()};
        l.appendChild(li);
      });
    }
    function escapeHtml(s){return s.replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c])}
    $('#f').addEventListener('submit',e=>{e.preventDefault();const v=$('#t').value.trim();if(!v)return;
      const items=load();items.push({text:v,done:false});save(items);$('#t').value='';render()});
    render();
    """
    html = _INDEX_SHELL.format(
        title="Todo", sub="Local-first, saves to your browser.",
        body=body, style=style, script=script, app_id="{APP_ID}",
    )
    readme = (
        "# Todo\n\nBuilt by AI Studio. Open `index.html` or serve the folder.\n"
    )
    return {"index.html": html, "README.md": readme}


def _counter() -> dict[str, str]:
    body = """
    <div style="display:flex;align-items:center;justify-content:center;gap:24px;padding:20px 0">
      <button class="b" id="dec">−</button>
      <div id="n" style="font-size:52px;font-weight:600;min-width:120px;text-align:center">0</div>
      <button class="b" id="inc">+</button>
    </div>
    <button id="reset" style="width:100%;margin-top:8px;padding:9px;border:1px solid var(--line);
      background:transparent;color:var(--muted);border-radius:10px;font-size:13px;cursor:pointer">Reset</button>
    """
    style = ".b{width:48px;height:48px;border:0;border-radius:12px;background:var(--accent);color:#fff;font-size:22px;font-weight:600;cursor:pointer}"
    script = """
    const K='aistudio.counter.v1';
    const el=document.getElementById('n');
    let n=parseInt(localStorage.getItem(K)||'0',10); el.textContent=n;
    const set=v=>{n=v;el.textContent=n;localStorage.setItem(K,String(n))};
    inc.onclick=()=>set(n+1); dec.onclick=()=>set(n-1); reset.onclick=()=>set(0);
    """
    return {
        "index.html": _INDEX_SHELL.format(
            title="Counter", sub="A tiny stateful counter.",
            body=body, style=style, script=script, app_id="{APP_ID}"),
        "README.md": "# Counter\n\nBuilt by AI Studio.\n",
    }


def _calculator() -> dict[str, str]:
    body = """
    <input id="display" readonly value="0" style="width:100%;padding:14px;font-size:24px;text-align:right;
      background:rgba(10,13,25,.8);border:1px solid var(--line);border-radius:10px;color:var(--text);margin-bottom:10px"/>
    <div id="pad" style="display:grid;grid-template-columns:repeat(4,1fr);gap:8px"></div>
    """
    style = """
    #pad button{padding:14px;border:1px solid var(--line);background:rgba(10,13,25,.7);color:var(--text);
      border-radius:10px;font-size:16px;cursor:pointer;transition:all .15s}
    #pad button:hover{border-color:var(--accent)}
    #pad button.op{background:var(--accent);color:#fff;border-color:transparent}
    #pad button.eq{background:var(--ok);color:#fff;border-color:transparent;grid-column:span 2}
    """
    script = """
    const d=document.getElementById('display'); const pad=document.getElementById('pad');
    const keys=['7','8','9','/','4','5','6','*','1','2','3','-','0','.','C','+','='];
    keys.forEach(k=>{const b=document.createElement('button');b.textContent=k;
      if('+-*/'.includes(k))b.classList.add('op');if(k==='=')b.classList.add('eq');
      b.onclick=()=>press(k);pad.appendChild(b)});
    function press(k){let v=d.value;
      if(k==='C'){d.value='0';return}
      if(k==='='){try{d.value=String(Function('return ('+v.replace(/[^-+*/.0-9()]/g,'')+')')())}catch{d.value='Err'}return}
      d.value = v==='0' && '0123456789.'.includes(k) ? k : v+k;
    }
    """
    return {
        "index.html": _INDEX_SHELL.format(
            title="Calculator", sub="Basic 4-function calculator.",
            body=body, style=style, script=script, app_id="{APP_ID}"),
        "README.md": "# Calculator\n\nBuilt by AI Studio.\n",
    }


REGISTRY: dict[str, Callable[[], dict[str, str]]] = {
    "todo": _todo,
    "counter": _counter,
    "calculator": _calculator,
    "calc": _calculator,
}


def pick(name: str, description: str = "") -> tuple[str, dict[str, str]]:
    """Choose a template from the project name/description.

    Returns (template_key, files). Falls back to "todo" (useful default for
    small-app SDLC demos) when nothing matches.
    """
    hay = f"{name} {description}".lower()
    for key in ("todo", "counter", "calculator", "calc"):
        if key in hay:
            return key, REGISTRY[key]()
    return "todo", REGISTRY["todo"]()
