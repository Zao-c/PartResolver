import {useState} from "react";
import {Select} from "antd";
import {Link} from "react-router-dom";
import {useResource, type Catalogue, type Drawing, type Sheet} from "./api";
import {usePrincipal} from "./shared";

export function AssemblyBench(){
  const principal=usePrincipal();
  const version="issue-B", configuration="630451-0200";
  const catalog=useResource<Catalogue>("product/catalogue",{version,configuration,principal});
  const assemblies=catalog.data?.assemblies ?? [];
  const [selected,choose]=useState("1349775-0101");
  const current=assemblies.find(item=>item.assembly_number===selected) ?? assemblies[0];
  const assembly=current?.assembly_number;
  const drawing=useResource<Drawing>(assembly?"drawing":null,{assembly,version,principal});
  const doc=drawing.data;
  const page=doc?.drawing_pdf_page;
  const verified=doc && doc.assembly_number===assembly && doc.verification==="verified" &&
    doc.expected_pdf_sha256 && doc.expected_pdf_sha256===doc.pdf_sha256;
  const preview=useResource<Sheet>(verified && page?"page":null,{page,version,principal,dpi:125});
  const sheet=preview.data;
  const ready=verified && sheet?.sha_matches && sheet.page===page && sheet.pdf_sha256===doc.pdf_sha256;
  const href="/drawings/"+encodeURIComponent(assembly||"")+"?"+new URLSearchParams({version,configuration});
  const loading=catalog.loading || drawing.loading || preview.loading;
  const error=catalog.error || drawing.error || preview.error;
  return <section className="assembly-bench" aria-label="装配图浏览">
    <div className="bench-tools"><b>装配图</b>
      <Select aria-label="按装配号找图" showSearch value={assembly} onChange={choose} placeholder="搜索装配号"
        options={assemblies.map(a=>({value:a.assembly_number,label:a.assembly_number}))}/>
      <span>{assemblies.length} 套</span>
    </div>
    <div className="drawing-bed">
      {ready ? <Link to={href}><img src={"data:image/png;base64,"+sheet.png_base64} alt={assembly+" 装配图 · PDF "+page+" 页"}/></Link>
        : <p role="status">{loading?"正在核对图纸…":error?"图纸读取失败":assembly?"图页需在审图页核对，暂不显示预览。":"暂无可浏览的装配图"}
        {error && <button onClick={catalog.error?catalog.retry:drawing.error?drawing.retry:preview.retry}>重试</button>}</p>}
    </div>
    {current && <footer><span>{ready?"PDF "+page+" 页  ·  ":""}{current.rows} 行物料</span><Link to={href}>打开审图 →</Link></footer>}
  </section>;
}
