import { useState } from "react";
import { Select } from "antd";

type Point = [number, number];
export type Mark = {
  label:string; positions:string[]; box:[number,number,number,number]; line:Point[];
  items:{id:number;part:string;position:string}[];
};
type Props = {
  png:string; marks:Mark[]; vision:string; principal:string; version:string;
  position:string; alt:string; region:number|null; strongest?:number|null;
};

function nearby(marks:Mark[], u:number, v:number, width:number, height:number) {
  return marks.flatMap((mark,i)=>{
    const [l,t,r,b] = mark.box;
    const x = Math.max(l,Math.min(r,u)), y = Math.max(t,Math.min(b,v));
    const points = [[x,y], ...mark.line];
    const distance = Math.min(...points.map(([a,b])=>Math.hypot((a-u)*width,(b-v)*height)));
    return distance<=22 ? [{i,distance}] : [];
  }).sort((a,b)=>a.distance-b.distance);
}

export function CalloutMap({png, marks, vision, principal, version, position, alt, region, strongest}:Props) {
  const [selected,setSelected] = useState<number>();
  const [empty,setEmpty] = useState(false);
  const [hits,setHits] = useState<number[]>([]);
  const active = selected == null ? undefined : marks[selected];
  const choose = (i:number) => {setSelected(i);setEmpty(false);};
  const label = (i:number) => (i+1)+" · 读数 "+marks[i].label+
    (marks[i].positions.length ? " / 表内 "+marks[i].positions.join("、") : " / 未核对")+
    (marks[i].line.length ? " · 有引线候选" : "");
  return <>
    <div style={{position:"relative",overflow:"hidden",border:"1px solid #ccd3dc"}}>
      <div style={{transformOrigin:"0 0",transform:region===null?"none":
        "translate("+(-100*(region%3))+"%,"+(-100*Math.floor(region/3))+"%) scale(3)"}}>
        <img alt={alt} src={"data:image/png;base64,"+png} draggable={false} style={{display:"block",width:"100%",cursor:"crosshair"}}
          onClick={e=>{
            const rect=e.currentTarget.getBoundingClientRect();
            const found=nearby(marks,(e.clientX-rect.left)/rect.width,(e.clientY-rect.top)/rect.height,rect.width,rect.height);
            setHits(found.map(h=>h.i));setSelected(found[0]?.i);setEmpty(!found.length);
          }}/>
        <svg viewBox="0 0 1000 1000" preserveAspectRatio="none" style={{position:"absolute",inset:0,width:"100%",height:"100%",pointerEvents:"none"}}>
          {marks.map((m,i)=>{
            const [l,t,r,b]=m.box,focus=selected===i;
            if (!focus && !m.positions.includes(position)) return null;
            const color=focus?"#b04000":"#007083";
            return <g key={i} stroke={color} fill="none">
              <rect x={1000*l-2} y={1000*t-3} width={1000*(r-l)+4} height={1000*(b-t)+6}
                strokeWidth={2} vectorEffect="non-scaling-stroke"/>
              {focus && m.line.length>0 && <polyline points={m.line.map(([x,y])=>[x*1000,y*1000].join(",")).join(" ")}
                  vectorEffect="non-scaling-stroke" strokeWidth={2}/>}
            </g>;
          })}
        </svg>
      </div>
      {region===null && strongest!=null && <span style={{position:"absolute",width:"33.333%",height:"33.333%",pointerEvents:"none",
        left:(strongest%3*100/3)+"%",top:(Math.floor(strongest/3)*100/3)+"%",boxShadow:"inset 0 0 0 2px #c63229"}}/>}
    </div>
    {vision==="unavailable" ? <p>未启用轻量图面识别，可手动核对。</p> : marks.length ?
      <Select aria-label={alt+"位号候选"} style={{width:"100%"}} value={selected} onChange={i=>{choose(i);setHits([]);}}
        placeholder="点击图内数字、引线端点，或在此选择" options={marks.map((_,i)=>({value:i,label:label(i)}))}/> :
      <p>未读出可靠位号，请核对原图。</p>}
    {hits.length>1 && <p>附近有多个标注 {hits.map(i=><button key={i} onClick={()=>choose(i)}>{i+1} · {marks[i].label}</button>)}</p>}
    <div role="status">
      {empty && "附近没有已定位的位号或引线端点，请放大后核对。"}
      {active && <p>{active.line.length?"橙线是疑似引出线，请核对端点。":"未找到可信引线。"}
        {!active.items.length && "读数无法对应本页物料表。"}
        {active.items.map(item=><a key={item.id} style={{display:"block"}} target="_blank" rel="noreferrer"
          href={"/api/product/local-catalogues/page?"+new URLSearchParams({principal,version,row:String(item.id)})}>
          核对物料行 · 位号 {item.position} · {item.part}</a>)}</p>}
    </div>
  </>;
}
