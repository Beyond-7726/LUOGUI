"""知识图谱组件：坐标来自 Python，前端只负责画与缩放。

为什么这么分工（与 G3 之前最大的不同）：

- **坐标不在前端算**。``domains/discovery/layout.py`` 已经把节点、折行、
  连线都算好了，「节点不重叠」「一个字都没截」是能在回归里断言的几何性质。
  放在 JS 里算就只剩截图能证明，而截图进不了回归。
- **前端只做视口变换**：缩放、拖动、居中、全图适配。这些都是对同一份坐标
  做矩阵变换，不需要重算布局，所以放大到 200% 也不会出现文字错位。
- **标签一律走 textContent**。节点标题来自资料原文，属于不可信输入，
  绝不拼进 innerHTML。

数据契约（``data``）：

    {
      "layout": {"width": float, "height": float,
                 "nodes": [{id,label,kind,level,x,y,w,h,lines,ref}],
                 "edges": [{parent,child,x1,y1,x2,y2}]},
      "dark": bool,
    }
"""

from __future__ import annotations

from typing import Any

from streamlit.components.v2 import component

HTML = (
    '<div class="map">'
    '<div class="toolbar" role="toolbar" aria-label="图谱操作"></div>'
    '<div class="canvas"><svg class="scene" xmlns="http://www.w3.org/2000/svg"></svg></div>'
    '<p class="help">滚轮缩放　·　拖动平移　·　点分支查看依据　·　点文件名打开原文</p>'
    "</div>"
)

CSS = """
.map{font:14px system-ui;color:var(--st-text-color,#384650)}
.toolbar{display:flex;gap:5px;flex-wrap:wrap;margin:0 0 10px;align-items:center}
.map button{font:inherit;cursor:pointer;border:1px solid transparent;border-radius:7px;
  padding:6px 10px;background:transparent;color:inherit}
.map button:hover,.map button:focus-visible{background:#8296ad26}
.map button:nth-of-type(2),.map button:nth-of-type(3){font-size:18px;line-height:20px;background:#8296ad18}
.map button.full{margin-left:auto;border-color:#889ba47a}
.map button.save{background:#325d59;color:#fff}
.map button.save:hover{background:#234944}
.canvas{overflow:hidden;border:1px solid #8798a94d;border-radius:14px;
  background-color:#fff;background-image:radial-gradient(#8798a938 0.85px,transparent 1px);background-size:18px 18px;
  height:clamp(370px,55vh,600px);position:relative;cursor:grab;touch-action:none}
.help{font-size:12px;opacity:.75;text-align:center;margin:10px 0}
.map.expanded{position:fixed;inset:0;z-index:2147483647;display:flex;flex-direction:column;
  padding:12px;box-sizing:border-box;background:var(--st-background-color,#fff)}
.map.expanded .canvas{flex:1;min-height:0;height:auto}
.map.expanded .help{display:none}
.canvas.dragging{cursor:grabbing}
.scene{display:block;width:100%;height:100%}
.map text{fill:var(--map-ink,#25333a)}
.map g[role=button]{cursor:pointer}
.map g[role=button]:focus rect{stroke-width:3}
.map .edge{stroke:#8198a2;stroke-width:1.4;fill:none}
.map .zoom-label{font-size:12px;opacity:.85;min-width:48px;text-align:center;font-variant-numeric:tabular-nums}
"""

JS = """export default function(component){
 const {data,parentElement,setTriggerValue}=component;
 const root=parentElement.querySelector('.map');
 const bar=root.querySelector('.toolbar');
 const canvas=root.querySelector('.canvas');
 const svg=root.querySelector('.scene');
 const ns='http://www.w3.org/2000/svg';
 const layout=(data&&data.layout)||{width:0,height:0,nodes:[],edges:[]};

 if(data.dark){root.style.setProperty('--map-ink','#edf2fa');root.style.color='#edf2fa';
   canvas.style.backgroundColor='#17212e';root.style.setProperty('--st-background-color','#17212e');}

 const make=(tag,attrs={},text)=>{const e=document.createElementNS(ns,tag);
   for(const [k,v] of Object.entries(attrs))e.setAttribute(k,v);
   if(text!==undefined)e.textContent=text;return e};

 // 视口：只做平移与缩放，不动节点坐标
 bar.replaceChildren();
 const view={k:1,x:0,y:0,min:0.001};
 const zoomLabel=document.createElement('span');zoomLabel.className='zoom-label';
 const apply=()=>{
   const w=canvas.clientWidth/view.k,h=canvas.clientHeight/view.k;
   svg.setAttribute('viewBox',`${view.x-w/2} ${view.y-h/2} ${w} ${h}`);
   zoomLabel.textContent=Number((view.k*100).toFixed(2))+'%'};
 const center=()=>{view.x=layout.width/2;view.y=layout.height/2;apply()};
 const fit=()=>{
   view.k=Math.min(canvas.clientWidth/(layout.width+48),canvas.clientHeight/(layout.height+48),4)||1;
   view.min=view.k/2;center()};
 const zoom=(factor,x=0,y=0)=>{
   const k=Math.max(view.min,Math.min(view.k*factor,6));
   view.x+=x*(1/view.k-1/k);view.y+=y*(1/view.k-1/k);view.k=k;apply()};
 const button=(label,action)=>{const b=document.createElement('button');
   b.type='button';b.textContent=label;b.onclick=action;bar.appendChild(b);return b};
 button('全图适配',fit);
 const plus=button('＋',()=>zoom(1.25)),minus=button('−',()=>zoom(0.8));
 plus.title='放大';minus.title='缩小';
 plus.setAttribute('aria-label','放大');minus.setAttribute('aria-label','缩小');
 bar.insertBefore(zoomLabel,minus);
 button('居中',center);
 button('适合宽度',()=>{
   view.k=Math.min(canvas.clientWidth/(layout.width+48),4);
   view.x=layout.width/2;view.y=Math.min(layout.height/2,canvas.clientHeight/(2*view.k)-24);apply()});
 const expand=(enabled)=>{
   root.classList.toggle('expanded',enabled);
   full.textContent=enabled?'退出全屏':'全屏查看';
   requestAnimationFrame(fit)};
 const full=button('全屏查看',async()=>{
   if(root.classList.contains('expanded')){
     if(root.matches(':fullscreen'))await document.exitFullscreen();
     expand(false);return}
   expand(true);
   try{await root.requestFullscreen()}catch{ /* 桌面不支持时保留窗口内全屏 */ }
   full.focus()});
 root.onfullscreenchange=()=>expand(root.matches(':fullscreen'));
 root.onkeydown=e=>{if(e.key==='Escape')expand(false)};
 full.className='full';
 button('保存全图 SVG',()=>{
   const copy=svg.cloneNode(true);
   copy.setAttribute('width',layout.width+48);copy.setAttribute('height',layout.height+48);
   copy.setAttribute('viewBox',`-24 -24 ${layout.width+48} ${layout.height+48}`);
   copy.setAttribute('font-family','Microsoft YaHei, sans-serif');
   copy.prepend(make('rect',{x:-24,y:-24,width:layout.width+48,height:layout.height+48,
     fill:data.dark?'#202a39':'#fff'}));
   copy.querySelectorAll('text').forEach(t=>t.setAttribute('fill',data.dark?'#edf2fa':'#25333a'));
   copy.querySelectorAll('path').forEach(p=>{p.setAttribute('fill','none');p.setAttribute('stroke','#8198a2')});
   const blob=new Blob([new XMLSerializer().serializeToString(copy)],{type:'image/svg+xml;charset=utf-8'});
   const a=document.createElement('a');a.href=URL.createObjectURL(blob);
   a.download='知识图谱.svg';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),30000)}).className='save';

 let hidden=false;
 const observer=new ResizeObserver(()=>{
   if(!canvas.clientWidth||!canvas.clientHeight){hidden=true;return}
   if(hidden){hidden=false;fit()}else apply()
 });observer.observe(canvas);

 // 拖动平移
 let drag=null;
 canvas.onpointerdown=e=>{drag={x:e.clientX,y:e.clientY,tx:view.x,ty:view.y};
   canvas.classList.add('dragging')};
 canvas.onpointermove=e=>{if(!drag)return;
   if(!canvas.hasPointerCapture(e.pointerId)){
     if(Math.hypot(e.clientX-drag.x,e.clientY-drag.y)<4)return;
     canvas.setPointerCapture(e.pointerId)}
   view.x=drag.tx-(e.clientX-drag.x)/view.k;
   view.y=drag.ty-(e.clientY-drag.y)/view.k;apply()};
 const stop=(e)=>{if(!drag)return;drag=null;canvas.classList.remove('dragging');
   if(e&&e.pointerId!==undefined&&canvas.hasPointerCapture(e.pointerId))
     canvas.releasePointerCapture(e.pointerId)};
 canvas.onpointerup=canvas.onpointercancel=stop;
 canvas.onpointerleave=e=>{if(!canvas.hasPointerCapture(e.pointerId))stop(e)};
 canvas.onwheel=e=>{e.preventDefault();
   const box=canvas.getBoundingClientRect();
   zoom(e.deltaY<0?1.2:1/1.2,e.clientX-box.left-box.width/2,e.clientY-box.top-box.height/2)};

 const draw=()=>{
   svg.replaceChildren();
   const group=make('g',{});
   // 先画线，再画盒子，避免线压住文字
   for(const edge of layout.edges||[]){
     group.appendChild(make('path',{class:'edge',
       d:`M ${edge.x1} ${edge.y1} C ${(edge.x1+edge.x2)/2} ${edge.y1}, ${(edge.x1+edge.x2)/2} ${edge.y2}, ${edge.x2} ${edge.y2}`}));
   }
   const fillOf={topic:'#dcece4',relation:'#e4ecf0',concept:'#e6eddf',source:'#f0e7d9'};
   const darkOf={topic:'#2f4a3f',relation:'#314159',concept:'#33422f',source:'#4a3f2c'};
   for(const node of layout.nodes||[]){
     const g=make('g',{role:'button',tabindex:0,'aria-label':node.label});
     g.appendChild(make('rect',{x:node.x,y:node.y,width:node.w,height:node.h,rx:8,
       fill:(data.dark?darkOf:fillOf)[node.kind]||'#e4ecf0',stroke:'#728b97'}));
     const lines=node.lines&&node.lines.length?node.lines:[node.label];
     lines.forEach((line,i)=>{
       g.appendChild(make('text',{x:node.x+12,y:node.y+21+i*19,'font-size':13},line));
     });
     g.appendChild(make('title',{},node.label));
     const id=node.id;
     g.onclick=()=>setTriggerValue('clicked',id);
     g.onkeydown=(e)=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();g.onclick()}};
     group.appendChild(g);
   }
   svg.appendChild(group);
   apply();
 };
 draw();
 requestAnimationFrame(fit);
 return ()=>observer.disconnect();
}"""

_map = component("luogui_knowledge_map", html=HTML, css=CSS.replace("}", "}\n"), js=JS)


def render(data: dict[str, Any], *, key: str):
    """渲染图谱。``data`` 必须含 ``layout``（由 ``layout_graph`` 产出）。

    **必须把组件返回值原样传出去**：调用方拿 ``.clicked`` 判断用户点了哪个节点。
    第一版这里漏了 ``return``，页面立刻报
    ``'NoneType' object has no attribute 'clicked'`` —— 而且只有界面用例能发现。
    """
    from luojia.ui.theme import load_theme

    from luojia.knowledge_map import MAX_BRANCHES
    if sum(node['kind'] == 'relation' for node in data['layout']['nodes']) >= MAX_BRANCHES:
        import streamlit as st
        st.caption(f'已显示 {MAX_BRANCHES} 条联系，达到单图上限。导出包含本图所有分支。')
    payload = {**data, "dark": load_theme() == "dark"}
    return _map(data=payload, key=key, on_clicked_change=lambda: None)
