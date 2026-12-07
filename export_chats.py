"""Export all Fleex chats to ONE standalone web page you can open any time, with Fleex switched off.

How to use: put this file in the Fleex folder (next to agent_data.json and the gallery folder) and run
    python export_chats.py
It writes fleex_chats.html next to it. Double-click that file to read your chats: search, tool cards and pictures included.
It is a read-only snapshot of the moment you ran the script; run it again to refresh it.

Options:  python export_chats.py [path to agent_data.json] [output.html]
Pictures are embedded in the page (big ones are shrunk when Pillow is installed, otherwise very big ones are left out).
"""
import base64
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "agent_data.json"
OUT = Path(sys.argv[2]) if len(sys.argv) > 2 else HERE / "fleex_chats.html"
MAX_IMG = 1_500_000  # bytes per embedded picture
MARK = re.compile(r"\[\[image:([^\]]+)\]\]")


def load_data(path: Path) -> dict:
    for p in (path, path.with_suffix(".bak")):  # same fallback Fleex itself uses when the main file is damaged
        try:
            return json.loads(p.read_text("utf-8"))
        except Exception as exc:
            print(f"could not read {p.name}: {exc}")
    sys.exit("No readable agent_data.json found. Put this script in the Fleex folder, or pass the file's path.")


def picture(gallery: Path, name: str):
    """A data: URI for one gallery picture, or None if it is missing or too big to embed."""
    f = gallery / Path(name).name  # the name only: never a path
    if not f.is_file():
        return None
    data, mime = f.read_bytes(), {"jpg": "jpeg", "jpeg": "jpeg", "webp": "webp", "gif": "gif"}.get(f.suffix.lower().lstrip("."), "png")
    if len(data) > MAX_IMG:
        try:
            import io
            from PIL import Image
            im = Image.open(f).convert("RGB")
            im.thumbnail((1280, 1280))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=85)
            data, mime = buf.getvalue(), "jpeg"
        except Exception:
            return None
    return f"data:image/{mime};base64," + base64.b64encode(data).decode()


def main():
    db = load_data(SRC)
    gallery = SRC.parent / "gallery"
    chats, wanted = [], set()
    for cid, c in db.get("chats", {}).items():
        msgs = []
        for m in c.get("msgs", []):
            msgs.append({k: m[k] for k in ("role", "content", "trace") if k in m})
            for t in m.get("trace") or []:
                wanted.update(MARK.findall(str(t.get("result", ""))))
            wanted.update(MARK.findall(str(m.get("content", ""))))
        chats.append({"id": cid, "title": c.get("title") or "(untitled)", "ts": c.get("ts") or 0, "archived": bool(c.get("archived")),
                      "kind": c.get("kind", "chat"), "msgs": msgs})
    chats.sort(key=lambda c: -c["ts"])
    images, skipped = {}, 0
    for name in sorted(wanted):
        uri = picture(gallery, name)
        if uri:
            images[name] = uri
        else:
            skipped += 1
    payload = {"chats": chats, "images": images, "exported": time.strftime("%Y-%m-%d %H:%M")}
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    OUT.write_text(PAGE.replace("/*DATA*/null", blob), "utf-8")
    print(f"Wrote {OUT}: {len(chats)} chats, {len(images)} pictures embedded" + (f", {skipped} picture(s) missing or too big" if skipped else "") + ".")


PAGE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Fleex chats</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#272b34;--side:#0f0f10;--card:#111;--line:#2d5560;--ac:#e8707a;--tx:#9fd8e8;--dim:#6f8791}
*{box-sizing:border-box}
body{margin:0;display:flex;height:100vh;background:var(--bg);color:var(--tx);font:13px ui-monospace,Consolas,monospace}
#side{width:300px;flex:none;background:var(--side);display:flex;flex-direction:column;padding:14px 10px 10px}
.logo{color:var(--ac);font-weight:700;font-size:16px;padding:0 10px;height:32px;display:flex;align-items:center}
.note{color:var(--dim);font-size:11px;padding:0 10px 10px}
#q{background:#1a1d22;color:var(--tx);border:1px solid var(--line);border-radius:6px;padding:7px 10px;font:inherit;margin:0 0 8px}
#list{flex:1;min-height:0;overflow:auto}
.it{padding:7px 10px;border-radius:6px;cursor:pointer;border:1px solid transparent}
.it:hover{background:#1a1d22}.it.on{background:#1c2028}
.it .t{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.it .d{color:var(--dim);font-size:11px;margin-top:2px}
#main{flex:1;min-width:0;overflow:auto;padding:16px 8%}
h2{margin:0 0 4px;color:var(--ac);font-size:16px}.meta{color:var(--dim);margin-bottom:14px}
.m{margin:10px 0;white-space:pre-wrap;line-height:1.55}
.u{color:#fff;background:#1c2028;padding:8px 12px;border-radius:8px;margin-left:22%}
details{border:1px solid var(--line);border-radius:6px;margin:6px 0;padding:4px 10px;color:var(--dim)}summary{cursor:pointer}
details div{white-space:pre-wrap;color:var(--tx);margin-top:6px}
img{max-width:min(520px,100%);border-radius:8px;margin:6px 0;display:block}
.code{border:1px solid var(--line);border-radius:6px;margin:8px 0;background:#0b0b0c}
.code .h{padding:4px 8px;color:var(--dim);border-bottom:1px solid var(--line)}
.code pre{margin:0;padding:8px;overflow:auto;white-space:pre;color:#cfe8ee}
.arch{color:var(--dim);font-size:11px}
mark{background:#5a2a30;color:#fff;border-radius:3px}
.empty{color:var(--dim);padding:30px 10px}
@media(max-width:700px){body{flex-direction:column}#side{width:100%;height:42vh}#main{padding:12px}.u{margin-left:8%}}
</style></head><body>
<div id="side"><div class="logo">⛵ Fleex chats</div><div class="note" id="note"></div>
<input id="q" placeholder="Search all chats…" autocomplete="off"><div id="list"></div></div>
<div id="main"><div class="empty">Pick a chat on the left.</div></div>
<script id="data" type="application/json">/*DATA*/null</script>
<script>
const P=JSON.parse(document.getElementById('data').textContent),$=s=>document.querySelector(s);
const el=(t,c,x)=>{const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e};
const when=ts=>ts?new Date(ts*1000).toLocaleString():'';
const MARK=/\[\[image:([^\]]+)\]\]/g;
let cur=null;
$('#note').textContent='Read-only copy made '+P.exported+' · '+P.chats.length+' chats';
function matches(c,q){if(!q)return true;q=q.toLowerCase();return c.title.toLowerCase().includes(q)||c.msgs.some(m=>(m.content||'').toLowerCase().includes(q)||(m.trace||[]).some(t=>String(t.result||'').toLowerCase().includes(q)))}
function drawList(){
  const q=$('#q').value.trim(),box=$('#list');box.textContent='';
  const hits=P.chats.filter(c=>matches(c,q));
  hits.forEach(c=>{const d=el('div','it'+(c.id===cur?' on':''));d.append(el('div','t',c.title));
    d.append(el('div','d',when(c.ts)+' · '+c.msgs.length+' msgs'+(c.archived?' · archived':'')+(c.kind=='code'?' · code':'')));
    d.onclick=()=>{cur=c.id;drawList();drawChat(c,q)};box.append(d)});
  if(!hits.length)box.append(el('div','empty','No chat matches.'));
}
function pics(text,into){for(const m of String(text||'').matchAll(MARK)){const u=P.images[m[1]];
  if(u){const i=el('img');i.src=u;i.alt=m[1];into.append(i)}else into.append(el('div','arch','(picture '+m[1]+' was not embedded)'))}}
function body(box,text,q){
  String(text||'').replace(MARK,'').split('```').forEach((part,i)=>{
    if(i%2==0){const s=el('span');if(q&&part.toLowerCase().includes(q.toLowerCase())){
        const re=new RegExp('('+q.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')+')','ig');part.split(re).forEach((x,k)=>{if(k%2){const m=el('mark',null,x);s.append(m)}else s.append(document.createTextNode(x))})}
      else s.textContent=part;box.append(s);return}
    const nl=part.indexOf('\n'),lang=(nl<0?part:part.slice(0,nl)).trim(),code=nl<0?'':part.slice(nl+1).replace(/\n$/,'');
    const w=el('div','code');w.append(el('div','h',lang||'code'));w.append(el('pre',null,code));box.append(w)});
}
function drawChat(c,q){
  const main=$('#main');main.textContent='';main.scrollTop=0;
  main.append(el('h2',null,c.title));main.append(el('div','meta',when(c.ts)+(c.archived?' · archived':'')));
  c.msgs.forEach(m=>{
    if(m.role=='user'){main.append(el('div','m u',m.content));return}
    (m.trace||[]).filter(t=>t.t=='tool').forEach(t=>{
      const d=el('details');d.append(el('summary',null,'🔧 '+t.name));
      d.append(el('div',null,JSON.stringify(t.args,null,1)+(t.result?'\n\n→ '+String(t.result).replace(MARK,''):'')));main.append(d);pics(t.result,main)});
    const b=el('div','m');body(b,m.content,q);main.append(b);pics(m.content,main);
    (m.trace||[]).filter(t=>t.t=='info').forEach(t=>main.append(el('div','m',t.text)));
  });
  const first=main.querySelector('mark');if(first)first.scrollIntoView({block:'center'});
}
$('#q').addEventListener('input',()=>{drawList();const c=P.chats.find(x=>x.id===cur);if(c)drawChat(c,$('#q').value.trim())});
drawList();if(P.chats.length){cur=P.chats[0].id;drawList();drawChat(P.chats[0],'')}
</script></body></html>
'''

if __name__ == "__main__":
    main()
